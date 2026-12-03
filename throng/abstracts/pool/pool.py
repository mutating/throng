import sys
from queue import Empty, Queue
from threading import Lock, Thread
from typing import List, Optional, Union

from cantok import SimpleToken

from throng.abstracts.pool.future import Future
from throng.abstracts.pool.lazy_runner_creator import LazyCommandRunnerCreator
from throng.abstracts.pool.runner_protocol import CommandRunnerProtocol
from throng.errors import (
    CannotKillAgainError,
    IsolateIsDestroyedError,
    IsolatePoolKilledError,
)


class IsolatePool:
    def __init__(self, manager: 'AbstractManager', size: int, reuse: bool, state: Optional[bytes], infrastructure_retries: int) -> None:
        if size <= 0:
            raise ValueError
        if infrastructure_retries <= 0:
            raise ValueError

        self.manager = manager
        self.queue = Queue()
        self.token = SimpleToken()
        self.killed = False
        self.infrastructure_retries = infrastructure_retries
        self.lock = Lock()

        self.threads = []
        self.state = state if state is not None else self.manager.read()
        self.creators: List[LazyCommandRunnerCreator] = []

        for _ in range(size):
            runner_creator = LazyCommandRunnerCreator(manager, self.state, reuse)
            self.creators.append(runner_creator)
            thread = Thread(target=self.work, args=(runner_creator,))
            thread.start()
            self.threads.append(thread)

    def run(self, series: Union[str, List[str]]) -> Future:
        with self.lock:
            if self.killed:
                raise IsolatePoolKilledError()
            if not series:
                raise ValueError

            future = Future(list(series) if isinstance(series, list) else series, [])
            self.queue.put(future)
            return future

    def work(self, runner_creator: LazyCommandRunnerCreator) -> None:
        while self.token:
            try:
                task: Future = self.queue.get(timeout=0.1)
            except Empty:
                continue

            try:
                series = task.series
                remaining_retries = self.infrastructure_retries
                while True:
                    try:
                        runner: CommandRunnerProtocol = runner_creator.get_runner()

                        if isinstance(series, str):
                            task.results.append(runner.run(series))
                        else:
                            task.results.extend(runner.chain(*series))
                        break

                    except IsolateIsDestroyedError:
                        runner_creator.reset()
                        if remaining_retries < 1:
                            raise
                        remaining_retries -= 1

            except BaseException as e:  # noqa: BLE001
                task.exception = e

            finally:
                task.done = True
                self.queue.task_done()

    def kill(self) -> None:
        with self.lock:
            if self.killed:
                raise CannotKillAgainError()
            self.killed = True

        self.queue.join()
        self.token.cancel()

        for thread in self.threads:
            thread.join()

        isolate_closing_errors: List[Exception] = []

        for runner_creator in self.creators:
            try:
                runner_creator.reset()
            except Exception as error:  # noqa: BLE001
                isolate_closing_errors.append(error)

        if isolate_closing_errors:
            if sys.version_info >= (3, 11):  # pragma: no cover (<py311)
                raise ExceptionGroup('Failed to clean up pool isolates.', isolate_closing_errors)
            raise isolate_closing_errors[0]  # pragma: no cover (>=py311)
