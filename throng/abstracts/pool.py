from dataclasses import dataclass
from queue import Empty, Queue
from threading import Lock, Thread
from typing import List, Optional, Protocol, Type, Union

from cantok import AbstractToken, DefaultToken, SimpleToken

from throng.abstracts.results import RunResultProtocol
from throng.errors import IsolateIsDestroyedError, IsolatePoolKilledError


@dataclass
class Future:
    series: List[str]
    results: List[RunResultProtocol]
    exception: Optional[BaseException] = None
    done: bool = False


class CommandRunnerProtocol(Protocol):
    def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> RunResultProtocol:
        ...


class LazyCommandRunnerCreator:
    def __init__(self, manager: 'AbstractManager', state: bytes, reuse: bool) -> None:
        self.manager = manager
        self.state = state
        self.reuse = reuse
        self.isolate: Optional[CommandRunnerProtocol] = None

    def get_runner(self) -> CommandRunnerProtocol:
        if self.reuse:
            return self.get_stable_isolate()
        return self.manager

    def get_stable_isolate(self) -> CommandRunnerProtocol:
        if self.isolate is not None:
            return self.isolate

        self.isolate = self.manager.get(self.state)
        return self.isolate

    def reset(self) -> None:
        if self.reuse and self.isolate is not None:
            isolate = self.isolate
            self.isolate = None
            isolate.kill()


class IsolatePool:
    def __init__(self, manager: 'AbstractManager', size: int, reuse: bool, state: Optional[bytes], retry: int) -> None:
        if size <= 0:
            raise ValueError
        if retry <= 0:
            raise ValueError

        self.manager = manager
        self.queue = Queue()
        self.token = SimpleToken()
        self.killed = False
        self.retry = retry
        self.lock = Lock()

        self.threads = []
        self.state = state if state is not None else self.manager.read()
        for _ in range(size):
            runner_creator = LazyCommandRunnerCreator(manager, self.state, reuse)
            thread = Thread(target=self.work, args=(runner_creator,))
            thread.start()
            self.threads.append(thread)

    def run(self, series: Union[str, List[str]]) -> Future:
        with self.lock:
            if self.killed:
                raise IsolatePoolKilledError()
            if not series:
                raise ValueError

            wrapped_series = list(series) if isinstance(series, list) else [series]
            future = Future(wrapped_series, [])
            self.queue.put(future)
            return future

    def work(self, runner_creator: LazyCommandRunnerCreator) -> None:
        while self.token:
            try:
                task: Future = self.queue.get(timeout=0.1)
            except Empty:
                continue

            try:
                times = 0
                while times <= self.retry:
                    runner: CommandRunnerProtocol = runner_creator.get_runner()

                    try:
                        results = [runner.run(command) for command in task.series]
                        task.results.extend(results)
                        break
                    except IsolateIsDestroyedError:
                        runner_creator.reset()
                        times += 1
            except BaseException as e:  # noqa: BLE001
                task.exception = e
            finally:
                task.done = True
                self.queue.task_done()

    def kill(self) -> None:
        with self.lock:
            self.killed = True

        self.queue.join()
        self.token.cancel()

        for thread in self.threads:
            thread.join()
