import sys
from collections import deque
from queue import Empty, Queue
from threading import Event, Lock, Thread
from types import TracebackType
from typing import Deque, Iterable, Iterator, List, Optional, Type, Union

from throng.abstracts.abstract_manager import AbstractManager
from throng.abstracts.pool.future import Future
from throng.abstracts.pool.lazy_runner_creator import LazyCommandRunnerCreator
from throng.abstracts.pool.runner_protocol import CommandRunnerProtocol
from throng.abstracts.results import RunResultProtocol
from throng.errors import (
    CannotKillAgainError,
    FastExitError,
    InfrastructureError,
    IsolatePoolKilledError,
)


class IsolatePool:
    def __init__(self, manager: 'AbstractManager', size: int, reuse: bool, state: Optional[bytes], infrastructure_retries: int, exit_fast_if_exception: Union[bool, Type[BaseException]], indicate_fast_exit: Union[bool, Type[BaseException]], original_exit_exception_wins: bool) -> None:  # noqa: PLR0913
        if size <= 0:
            raise ValueError(f'Isolate pool size must be at least 1, got {size!r}.')
        if infrastructure_retries <= 0:
            raise ValueError(f'infrastructure_retries must be at least 1 for an isolate pool, got {infrastructure_retries!r}.')

        self.manager = manager
        self.queue: Queue[Future] = Queue()
        self.killed = False
        self.infrastructure_retries = infrastructure_retries
        self.exit_fast_if_exception = exit_fast_if_exception
        self.indicate_fast_exit = indicate_fast_exit
        self.original_exit_exception_wins = original_exit_exception_wins
        self.lock = Lock()

        self.threads = []
        self.worker_finished: List[Event] = []
        self._isolate_closing_errors: List[Optional[Exception]] = [None] * size
        self.state = state if state is not None else self.manager.read()
        self.creators: List[LazyCommandRunnerCreator] = []

        for worker_index in range(size):
            runner_creator = LazyCommandRunnerCreator(manager, self.state, reuse)
            self.creators.append(runner_creator)
            finished = Event()
            thread = Thread(target=self.work, args=(runner_creator, finished, worker_index))
            thread.start()
            self.threads.append(thread)
            self.worker_finished.append(finished)

    def __enter__(self) -> 'IsolatePool':
        return self

    def __exit__(self, exc_type: Optional[Type[BaseException]], exc_value: Optional[BaseException], traceback: Optional[TracebackType]) -> None:
        if exc_value is not None and (self.exit_fast_if_exception is True or (not isinstance(self.exit_fast_if_exception, bool) and isinstance(exc_value, self.exit_fast_if_exception))):
            try:
                killed_fast = self.kill(fast=True)
            except BaseException as exception:
                if self.original_exit_exception_wins:
                    raise exc_value from exception
                raise exception from exc_value
            if killed_fast:
                if self.indicate_fast_exit is True:
                    if self.original_exit_exception_wins:
                        raise exc_value from FastExitError('The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.')
                    raise FastExitError('The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.') from exc_value
                if not isinstance(self.indicate_fast_exit, bool):
                    if self.original_exit_exception_wins:
                        raise exc_value from self.indicate_fast_exit
                    raise self.indicate_fast_exit from exc_value
        else:
            self.kill()

    def run(self, series: Union[str, List[str]]) -> Future:
        if not series:
            raise ValueError('Expected a non-empty command string or a non-empty list of commands.')

        with self.lock:
            if self.killed:
                raise IsolatePoolKilledError('Cannot submit commands after isolate pool shutdown has started.')

            future = Future(list(series) if isinstance(series, list) else series, [])
            self.queue.put(future)
            return future

    def run_many(self, jobs: Iterable[Union[str, List[str]]], *, exception: Union[bool, BaseException, Type[BaseException]] = True) -> Iterator[List[RunResultProtocol]]:
        size = len(self.threads)
        pending: Deque[Future] = deque()

        for job in jobs:
            pending.append(self.run(job))
            if len(pending) == size:
                yield pending.popleft().wait(exception=exception)

        while pending:
            yield pending.popleft().wait(exception=exception)

    def work(self, runner_creator: LazyCommandRunnerCreator, finished: Event, worker_index: int) -> None:
        try:
            while True:
                try:
                    task: Future = self.queue.get(timeout=0.1)
                except Empty:
                    with self.lock:
                        should_stop = self.killed and self.queue.empty()

                    if should_stop:
                        break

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

                        except InfrastructureError:
                            reset_error = runner_creator.reset()
                            if reset_error is not None:
                                task.exception = reset_error
                                break
                            if remaining_retries < 1:
                                raise
                            remaining_retries -= 1

                except BaseException as e:  # noqa: BLE001
                    task.exception = e

                finally:
                    task.done.set()
                    self.queue.task_done()

            self._isolate_closing_errors[worker_index] = runner_creator.reset()
        finally:
            finished.set()

    def kill(self, *, fast: bool = False) -> bool:
        with self.lock:
            if self.killed:
                raise CannotKillAgainError('Shutdown has already been requested for this isolate pool.')
            self.killed = True

        interrupted: Optional[KeyboardInterrupt] = None
        fast_passed: bool = False

        while True:
            try:
                if not fast:
                    self.queue.join()
                else:
                    while True:
                        try:
                            future = self.queue.get_nowait()
                            future.exception = FastExitError(
                                f'The command series {future.series!r} was cancelled because the isolate pool was shut down with fast=True.',
                            )
                            future.done.set()
                            fast_passed = True
                        except Empty:
                            break
                        self.queue.task_done()

                # An interrupted join can mark a running thread as stopped on CPython 3.11.
                for finished in self.worker_finished:
                    finished.wait()

                for thread in self.threads:
                    thread.join()
                break  # pragma: no cover (Windows and <py310)

            except KeyboardInterrupt as error:
                if interrupted is None:
                    interrupted = error

        isolate_closing_errors = [error for error in self._isolate_closing_errors if error is not None]
        self._isolate_closing_errors.clear()

        cleanup_error: Optional[Exception] = None
        if isolate_closing_errors:
            if sys.version_info >= (3, 11):  # pragma: no cover (<py311)
                cleanup_error = ExceptionGroup('Failed to clean up pool isolates.', isolate_closing_errors)
            else:
                cleanup_error = isolate_closing_errors[0]  # pragma: no cover (>=py311)

        if interrupted is not None:
            if cleanup_error is not None:
                raise interrupted from cleanup_error
            raise interrupted
        if cleanup_error is not None:
            raise cleanup_error

        return fast_passed
