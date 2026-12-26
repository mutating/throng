import re
import sys
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from queue import Empty, Queue
from shlex import join as shell_join
from sqlite3 import connect
from threading import Barrier, Event, Lock, current_thread, get_ident
from types import SimpleNamespace

import pytest
from cantok import DefaultToken
from full_match import match
from locklib import LockTraceWrapper

from throng.abstracts.abstract_manager import AbstractManager
from throng.abstracts.pool import pool as pool_module
from throng.abstracts.pool.future import Future
from throng.abstracts.pool.proxy_manager import ProxyManagerWithState
from throng.abstracts.results import SimpleRunResult
from throng.errors import (
    CannotKillAgainError,
    FastExitError,
    InfrastructureError,
    InterruptedInstallationError,
    IsolatePoolKilledError,
    PreparationCommandFailedError,
    ThrongError,
)
from throng.extensions.directories.isolate import DirectoriesIsolate
from throng.extensions.directories.manager import DirectoriesManager
from throng.extensions.local.isolate import LocalIsolate
from throng.extensions.local.manager import LocalManager

INSTALLATION_FAILURE_MESSAGE = 'Failed to install packages in the isolate.'
PREPARATION_FAILURE_MESSAGE = 'Failed to execute the isolate preparation commands.'
POOL_SUBMISSION_REJECTED_MESSAGE = 'Cannot submit commands after isolate pool shutdown has started.'
POOL_SHUTDOWN_ALREADY_REQUESTED_MESSAGE = 'Shutdown has already been requested for this isolate pool.'


@pytest.mark.parametrize('reuse', [False, True])
@pytest.mark.parametrize(
    ('options', 'error_type', 'message'),
    [
        pytest.param({'size': 0}, ValueError, 'Isolate pool size must be at least 1, got 0.', id='zero-size'),
        pytest.param({'size': -1}, ValueError, 'Isolate pool size must be at least 1, got -1.', id='negative-size'),
        pytest.param({'infrastructure_retries': 0}, ValueError, 'infrastructure_retries must be at least 1 for an isolate pool, got 0.', id='zero-retries'),
        pytest.param({'infrastructure_retries': -1}, ValueError, 'infrastructure_retries must be at least 1 for an isolate pool, got -1.', id='negative-retries'),
        pytest.param({}, OSError, 'snapshot unavailable', id='snapshot-failure'),
    ],
)
def test_pool_validates_before_starting_workers(monkeypatch, tmp_path, reuse, options, error_type, message):  # noqa: PLR0913
    """Fail validation or snapshot acquisition before starting threads or creating isolates."""
    manager = LocalManager(tmp_path, None)
    original_read = manager.read
    read_error = OSError(message) if error_type is OSError else None
    reads = []

    def read_state():
        reads.append(None)
        if read_error is not None:
            raise read_error
        return original_read()

    def unexpected_start(*_args, **_options):
        pytest.fail('Invalid pool initialization attempted to create a worker or isolate.')

    monkeypatch.setattr(manager, 'read', read_state)
    monkeypatch.setattr(manager, '_get', unexpected_start)
    monkeypatch.setattr('throng.abstracts.pool.pool.Thread', unexpected_start)

    parameters = {'size': 1, 'reuse': reuse, **options}
    with pytest.raises(error_type, match=match(message)) as caught:
        manager.pool(**parameters)

    if read_error is not None:
        assert caught.value is read_error
    assert len(reads) == (1 if read_error is not None else 0)


@pytest.mark.parametrize('series', ['', []])
@pytest.mark.parametrize('reuse', [False, True])
@pytest.mark.parametrize('closed', [False, True], ids=['open', 'closed'])
def test_pool_rejects_empty_series(monkeypatch, tmp_path, series, reuse, closed):
    """Reject empty input before acquiring the admission lock in open and closed pools."""
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    created = []

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        created.append(isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    trace = LockTraceWrapper(pool_module.Lock())
    monkeypatch.setattr(pool_module, 'Lock', lambda: trace)
    pool = manager.pool(size=1, reuse=reuse)
    if closed:
        pool.kill()

    caller = get_ident()
    offset = len(trace.trace)
    try:
        with pytest.raises(ValueError, match=match('Expected a non-empty command string or a non-empty list of commands.')):
            pool.run(series)
        assert all(event.thread_id != caller for event in trace.trace[offset:])
    finally:
        if not closed:
            pool.kill()
    assert created == []
    assert not pool.threads[0].is_alive()


@pytest.mark.parametrize('series', ['command', ['first', 'second']])
@pytest.mark.parametrize('reuse', [False, True])
def test_pool_rejects_requests_during_and_after_shutdown(monkeypatch, series, reuse):
    """Report the same shutdown errors while the first kill is pending and after it returns."""
    pool = LocalManager('.', None).pool(size=1, reuse=reuse)
    entered, release = Event(), Event()
    join_queue = pool.queue.join

    def hold_shutdown():
        entered.set()
        assert release.wait(5)
        join_queue()

    def assert_rejects_requests():
        with pytest.raises(IsolatePoolKilledError, match=match(POOL_SUBMISSION_REJECTED_MESSAGE)):
            pool.run(series)
        with pytest.raises(CannotKillAgainError, match=match(POOL_SHUTDOWN_ALREADY_REQUESTED_MESSAGE)):
            pool.kill()

    monkeypatch.setattr(pool.queue, 'join', hold_shutdown)
    with ThreadPoolExecutor(max_workers=1) as executor:
        shutdown = executor.submit(pool.kill)
        try:
            assert entered.wait(5)
            assert_rejects_requests()
        finally:
            release.set()
        shutdown.result(timeout=5)

    assert_rejects_requests()


@pytest.mark.parametrize('setting', ['packages', 'prepare'])
@pytest.mark.parametrize('cause_message', ['', 'setup failed [plugin].'])
@pytest.mark.parametrize('series', ['command', ['first', 'second']])
@pytest.mark.parametrize('reuse', [False, True])
def test_pool_reports_setup_failure_message(monkeypatch, tmp_path, setting, cause_message, series, reuse):  # noqa: PLR0913
    """Report the original setup cause and stop after cleaning the failed isolate."""
    manager = DirectoriesManager(tmp_path, **{setting: ['setup']})
    original_get = manager._get
    cause = RuntimeError(cause_message)
    if setting == 'packages':
        error_type = InterruptedInstallationError
        message = cause_message or INSTALLATION_FAILURE_MESSAGE
    else:
        error_type = PreparationCommandFailedError
        message = PREPARATION_FAILURE_MESSAGE
    created, operations = [], []

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        created.append((isolate, options['token']))
        close = isolate.kill

        def fail_setup(command, token):
            operations.append((command, token))
            raise cause

        def close_isolate():
            close()
            operations.append(('close', isolate))

        monkeypatch.setattr(isolate, '_run', fail_setup)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)

    pool = manager.pool(size=1, reuse=reuse)
    try:
        future = pool.run(series)
    finally:
        pool.kill()

    assert future.done.is_set()
    assert future.results == []
    assert isinstance(future.exception, error_type)
    assert re.fullmatch(match(message), str(future.exception)) is not None
    assert future.exception.__cause__ is cause
    [(isolate, token)] = created
    setup = 'pip install setup' if setting == 'packages' else 'setup'
    assert operations == [(setup, token), ('close', isolate)]
    assert not isolate.path.exists()


@pytest.mark.parametrize('reuse', [False, True])
@pytest.mark.parametrize('chain', [False, True], ids=['single', 'chain'])
def test_pooled_run_preserves_result_when_cleanup_fails(monkeypatch, tmp_path, reuse, chain):
    """Keep completed results without replaying a task when its isolate fails to close."""
    python = Path(sys.executable).as_posix()
    commands = [shell_join([python, '-c', "import sys; print('output'); print('diagnostic', file=sys.stderr); sys.exit(7)"])]
    if chain:
        commands.append(shell_join([python, '-c', "print('second')"]))
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    error = InfrastructureError('worker lost during cleanup')
    created, executions, closed = [], [], []

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        created.append(isolate)
        run, close = isolate._run, isolate.kill

        def execute(command, **run_options):
            result = run(command, **run_options)
            executions.append((command, result))
            return result

        def fail_close():
            close()
            closed.append(isolate)
            raise error

        monkeypatch.setattr(isolate, '_run', execute)
        monkeypatch.setattr(isolate, 'kill', fail_close)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)

    shutdown = nullcontext()
    if reuse:
        shutdown = pytest.raises(ExceptionGroup if sys.version_info >= (3, 11) else InfrastructureError)
    pool = manager.pool(size=1, reuse=reuse)
    try:
        future = pool.run(commands if chain else commands[0])
    finally:
        with shutdown as caught:
            pool.kill()

    assert future.done.is_set()
    assert future.exception is None
    assert [command for command, _ in executions] == commands
    assert len(future.results) == len(commands)
    assert all(result is original for result, (_, original) in zip(future.results, executions))
    assert future.results[0].success is False
    assert future.results[0].returncode == 7
    assert future.results[0].stdout == 'output\n'
    assert future.results[0].stderr == 'diagnostic\n'
    [isolate] = created
    assert closed == [isolate]
    assert not isolate.path.exists()
    if reuse:
        if sys.version_info >= (3, 11):
            assert caught.value.exceptions == (error,)
        else:
            assert caught.value is error


@pytest.mark.parametrize('error_type', [None, RuntimeError, KeyboardInterrupt], ids=['normal-exit', 'exceptional-exit', 'keyboard-interrupt'])
def test_pool_context_manager_shuts_down_workers(tmp_path, error_type):
    """Drain jobs and preserve body exceptions when fast exit is disabled."""
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, exit_fast_if_exception=False)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'from pathlib import Path; print(Path.cwd())'])
    failure = error_type('pool context body failed') if error_type is not None else None
    expectation = pytest.raises(error_type, match=match('pool context body failed')) if error_type is not None else nullcontext()

    try:
        with expectation as caught, pool as entered:
            assert entered is pool
            future = entered.run(command)
            if failure is not None:
                raise failure

        if failure is not None:
            assert caught.value is failure
        assert pool.killed
        assert all(not thread.is_alive() for thread in pool.threads)
        assert future.done.is_set()
        assert future.exception is None
        [result] = future.results
        assert result.success
        assert not Path(result.stdout.strip()).exists()
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_manager_exits_fast_on_exception(monkeypatch, tmp_path, wins, error_type):
    """Cancel queued work and shape the exception escaping the context.

    With original_exit_exception_wins (the default) the body exception propagates
    and FastExitError becomes its cause; otherwise FastExitError propagates and the
    body exception becomes its cause. The worker is blocked in the first command, so
    the second command is still queued when the context exits. Releasing it while the
    queue is drained keeps shutdown deterministic without racing the worker.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    queued = shell_join([python, '-c', "print('queued')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    failure = error_type('pool context body failed')
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    expectation = pytest.raises(error_type if wins else FastExitError)
    try:
        with expectation as caught, pool:
            blocking_future = pool.run(blocking)
            assert started.wait(10)
            queued_future = pool.run(queued)
            raise failure

        fast_exit_message = 'The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.'
        if wins:
            assert caught.value is failure
            assert isinstance(caught.value.__cause__, FastExitError)
            assert str(caught.value.__cause__) == fast_exit_message
        else:
            assert caught.value.__cause__ is failure
            assert str(caught.value) == fast_exit_message
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        assert queued_future.done.is_set()
        assert isinstance(queued_future.exception, FastExitError)
        assert str(queued_future.exception) == f'The command series {queued!r} was cancelled because the isolate pool was shut down with fast=True.'
        assert pool.killed
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_exits_fast_on_exception_reuse_false(monkeypatch, tmp_path, wins, error_type):
    """Shape the escaping exception per wins even when every task gets a fresh isolate.

    With reuse=False the pool keeps no stable isolate — cleanup runs through the
    per-task scope instead of the worker's reset — so ``creators[i].isolate``
    stays None. The fast exit must still cancel the queued task and let
    original_exit_exception_wins decide the escape exactly as in the reuse=True
    lifecycle, proving wins is orthogonal to the isolate-reuse mode.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    queued = shell_join([python, '-c', "print('queued')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=False, original_exit_exception_wins=wins)
    failure = error_type('pool context body failed')
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    fast_exit_message = 'The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.'
    expectation = pytest.raises(error_type if wins else FastExitError)
    try:
        with expectation as caught, pool:
            blocking_future = pool.run(blocking)
            assert started.wait(10)
            queued_future = pool.run(queued)
            raise failure

        # No stable isolate exists under reuse=False; cleanup went through the scope.
        assert all(creator.isolate is None for creator in pool.creators)
        if wins:
            assert caught.value is failure
            assert isinstance(caught.value.__cause__, FastExitError)
            assert str(caught.value.__cause__) == fast_exit_message
        else:
            assert caught.value.__cause__ is failure
            assert str(caught.value) == fast_exit_message
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        assert queued_future.done.is_set()
        assert isinstance(queued_future.exception, FastExitError)
        assert pool.killed
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('trigger', ['kill-in-body', 'reentry'])
@pytest.mark.parametrize('wins', [True, False])
def test_pool_exit_cannot_kill_again_shaped_per_wins(tmp_path, wins, trigger):
    """Shape the escape when shutdown was already requested before __exit__ runs.

    Whether the body calls pool.kill() itself or the pool is re-entered after a
    first clean exit, the kill(fast=True) inside __exit__ meets
    CannotKillAgainError. original_exit_exception_wins then decides whether the
    body exception or that shutdown error leads the escape.
    """
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    failure = RuntimeError('body failed')
    expectation = pytest.raises(RuntimeError if wins else CannotKillAgainError)
    try:
        if trigger == 'reentry':
            with pool:
                pass
        with expectation as caught, pool:
            if trigger == 'kill-in-body':
                pool.kill()
            raise failure

        if wins:
            assert caught.value is failure
            assert isinstance(caught.value.__cause__, CannotKillAgainError)
        else:
            assert isinstance(caught.value, CannotKillAgainError)
            assert caught.value.__cause__ is failure
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('indicate', [True, RuntimeError])
@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_class_match_shapes_per_wins_and_indicate(monkeypatch, tmp_path, wins, indicate):
    """Shape the escape when the fast-exit gate is a class the body exception matches.

    exit_fast_if_exception=ValueError with a UnicodeError body matches through
    subclassing, so the fast path runs and original_exit_exception_wins decides
    whether the body exception or the indicator leads. This pins the class gate
    together with the shaping, a combination no single-flag test covers.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    original_run = LocalIsolate._run

    def execute(isolate, command, **options):
        if command == first:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = LocalManager(tmp_path, None).pool(
        size=1,
        reuse=True,
        exit_fast_if_exception=ValueError,
        indicate_fast_exit=indicate,
        original_exit_exception_wins=wins,
    )
    original_get_nowait = pool.queue.get_nowait

    def drain_then_release():
        try:
            return original_get_nowait()
        except Empty:
            release.set()
            raise

    monkeypatch.setattr(pool.queue, 'get_nowait', drain_then_release)
    failure = UnicodeError('body failed')
    fast_exit_message = 'The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.'
    expected_type = UnicodeError if wins else (FastExitError if indicate is True else indicate)
    expectation = pytest.raises(expected_type)
    try:
        with expectation as caught, pool:
            pool.run(first)
            assert started.wait(10)
            pool.run(second)
            raise failure

        if wins:
            assert caught.value is failure
            cause = caught.value.__cause__
            assert isinstance(cause, FastExitError if indicate is True else indicate)
            if indicate is True:
                assert str(cause) == fast_exit_message
        else:
            assert caught.value.__cause__ is failure
            if indicate is True:
                assert str(caught.value) == fast_exit_message
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_fast_kill_cancel_and_cleanup_error_shape_per_wins(monkeypatch, tmp_path, wins):  # noqa: PLR0915
    """A cleanup failure outranks the fast-exit indicator and is shaped by wins.

    kill(fast=True) first cancels the queued task, then the worker's reset()
    raises during isolate cleanup, so kill() raises an ExceptionGroup before it
    can return killed_fast — the FastExitError indicator never escapes. With
    original_exit_exception_wins the body exception then leads (cleanup failure
    as its cause); otherwise the cleanup failure leads.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    queued = shell_join([python, '-c', "print('queued')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    cleanup_error = OSError('cleanup failed')
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    failure = RuntimeError('body failed')
    cleanup_type = ExceptionGroup if sys.version_info >= (3, 11) else OSError
    expectation = pytest.raises(RuntimeError if wins else cleanup_type)
    try:
        with expectation as caught, pool:
            blocking_future = pool.run(blocking)
            assert started.wait(10)
            queued_future = pool.run(queued)
            isolate = pool.creators[0].isolate
            close = isolate.kill

            def fail_close():
                close()
                raise cleanup_error

            monkeypatch.setattr(isolate, 'kill', fail_close)
            raise failure

        # The queued task was cancelled during the drain, before the cleanup failure.
        assert queued_future.done.is_set()
        assert isinstance(queued_future.exception, FastExitError)
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        cleanup = caught.value.__cause__ if wins else caught.value
        if wins:
            assert caught.value is failure
        else:
            assert caught.value.__cause__ is failure
        if sys.version_info >= (3, 11):
            assert cleanup.exceptions == (cleanup_error,)
        else:
            assert cleanup is cleanup_error
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_slow_shutdown_cleanup_error_ignores_wins(monkeypatch, tmp_path, wins):
    """A cleanup failure on the slow-shutdown branch escapes without wins shaping.

    With exit_fast_if_exception=False (or a non-matching class) __exit__ takes the
    else branch and calls the slow kill() with no try/except, so a cleanup failure
    propagates as-is for both wins values and the body exception is only its
    implicit context — wins never applies here.
    """
    pool = DirectoriesManager(tmp_path).pool(
        size=1, reuse=True, exit_fast_if_exception=False, original_exit_exception_wins=wins,
    )
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    cleanup_error = OSError('cleanup failed')
    failure = RuntimeError('body failed')
    cleanup_type = ExceptionGroup if sys.version_info >= (3, 11) else OSError
    try:
        future = pool.run(command)
        future.wait()
        isolate = pool.creators[0].isolate
        close = isolate.kill

        def fail_close():
            close()
            raise cleanup_error

        monkeypatch.setattr(isolate, 'kill', fail_close)
        with pytest.raises(cleanup_type) as caught, pool:
            raise failure

        assert caught.value.__cause__ is None
        assert caught.value.__context__ is failure
        if sys.version_info >= (3, 11):
            assert caught.value.exceptions == (cleanup_error,)
        else:
            assert caught.value is cleanup_error
        assert future.exception is None
        assert not isolate.path.exists()
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('indicate', [True, RuntimeError])
def test_pool_default_pool_differs_from_legacy_wins_false(monkeypatch, tmp_path, indicate):
    """A pool built without the kwarg uses the new default, not the legacy escape.

    Users who relied on the pre-feature default (the indicator leading) must now
    pass original_exit_exception_wins=False explicitly. A queued task is dropped
    so the indicator fires: the no-kwarg pool lets the body exception lead, while
    the wins=False pool lets the indicator lead — the two escapes differ.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    original_run = LocalIsolate._run

    def execute(isolate, command, **options):
        if command == first:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    manager = LocalManager(tmp_path, None)
    failure = RuntimeError('body failed')

    def escape(legacy):
        # The default case builds the pool without the kwarg at all, so the
        # factory default itself is what gets pinned, not an explicit True.
        options = {} if legacy is False else {'original_exit_exception_wins': False}
        pool = manager.pool(size=1, reuse=True, indicate_fast_exit=indicate, **options)
        original_get_nowait = pool.queue.get_nowait

        def drain_then_release():
            try:
                return original_get_nowait()
            except Empty:
                release.set()
                raise

        monkeypatch.setattr(pool.queue, 'get_nowait', drain_then_release)
        started.clear()
        release.clear()
        expectation = pytest.raises(RuntimeError if legacy is False else (FastExitError if indicate is True else indicate))
        try:
            with expectation as caught, pool:
                pool.run(first)
                assert started.wait(10)
                pool.run(second)
                raise failure
            return caught.value
        finally:
            release.set()
            if not pool.killed:
                pool.kill()

    default_escape = escape(False)
    assert default_escape is failure
    legacy_escape = escape(True)
    assert legacy_escape.__cause__ is failure
    assert isinstance(legacy_escape, FastExitError if indicate is True else indicate)


@pytest.mark.parametrize('wins', [True, False])
def test_pool_exit_reports_keyboard_interrupt_from_fast_kill(monkeypatch, tmp_path, wins):
    """A KeyboardInterrupt raised inside kill(fast=True) is shaped by wins.

    kill() defers the interrupt until cleanup and joins finish, then re-raises
    it. Because that happens inside __exit__'s try/except, wins decides whether
    the body exception or the interrupt leads: wins=True lets the body escape
    with the interrupt as its cause, wins=False lets the interrupt escape with
    the body as its cause. The queued task is still cancelled by the drain.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    queued = shell_join([python, '-c', "print('queued')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    interrupt = KeyboardInterrupt('interrupt during shutdown')
    original_wait = pool.worker_finished[0].wait
    waits = []

    def wait_with_interrupt():
        waits.append(None)
        if len(waits) == 1:
            raise interrupt
        return original_wait()

    monkeypatch.setattr(pool.worker_finished[0], 'wait', wait_with_interrupt)
    failure = RuntimeError('pool context body failed')
    expectation = pytest.raises(RuntimeError if wins else KeyboardInterrupt)
    try:
        with expectation as caught, pool:
            blocking_future = pool.run(blocking)
            assert started.wait(10)
            queued_future = pool.run(queued)
            raise failure

        assert len(waits) == 2
        if wins:
            assert caught.value is failure
            assert caught.value.__cause__ is interrupt
        else:
            assert caught.value is interrupt
            assert caught.value.__cause__ is failure
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        assert queued_future.done.is_set()
        assert isinstance(queued_future.exception, FastExitError)
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_exit_chains_keyboard_interrupt_with_cleanup_error(monkeypatch, tmp_path, wins):  # noqa: PLR0915
    """A deferred interrupt plus a cleanup failure during one fast shutdown.

    kill() raises ``interrupted from cleanup_error`` when both happen. Inside
    __exit__ wins then re-links the escape: wins=True surfaces the body exception
    with the interrupt as its cause (the cleanup failure stays reachable through
    the interrupt), while wins=False surfaces the interrupt with the body as its
    cause — and because that re-raise overwrites the interrupt's own __cause__,
    the cleanup failure drops out of the explicit chain. This pins that loss.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    queued = shell_join([python, '-c', "print('queued')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    cleanup_error = OSError('cleanup failed')
    isolate = None
    interrupt = KeyboardInterrupt('interrupt during shutdown')
    waits = []
    failure = RuntimeError('pool context body failed')
    expectation = pytest.raises(RuntimeError if wins else KeyboardInterrupt)
    try:
        with expectation as caught, pool:
            blocking_future = pool.run(blocking)
            assert started.wait(10)
            queued_future = pool.run(queued)
            isolate = pool.creators[0].isolate
            close = isolate.kill

            def fail_close():
                close()
                raise cleanup_error

            monkeypatch.setattr(isolate, 'kill', fail_close)
            original_wait = pool.worker_finished[0].wait

            def wait_with_interrupt():
                waits.append(None)
                if len(waits) == 1:
                    raise interrupt
                return original_wait()

            monkeypatch.setattr(pool.worker_finished[0], 'wait', wait_with_interrupt)
            raise failure

        assert len(waits) == 2
        if wins:
            assert caught.value is failure
            assert caught.value.__cause__ is interrupt
            cause_of_interrupt = interrupt.__cause__
            assert isinstance(cause_of_interrupt, ExceptionGroup if sys.version_info >= (3, 11) else OSError)
        else:
            assert caught.value is interrupt
            assert caught.value.__cause__ is failure
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        assert queued_future.done.is_set()
        assert isinstance(queued_future.exception, FastExitError)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_exit_slow_path_reports_kill_time_interrupt_after_body_interrupt(monkeypatch, tmp_path, wins):
    """On the slow branch a kill-time interrupt replaces the body exception.

    With exit_fast_if_exception=False __exit__ calls the slow kill() with no
    try/except, so wins never applies. A KeyboardInterrupt raised during that
    kill is deferred until cleanup and joins finish, then escapes on its own —
    the body exception is only its implicit context. Both wins values behave the
    same, pinning that wins is inert on this branch.
    """
    gate = Barrier(2, timeout=10)
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        gate.wait()
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, exit_fast_if_exception=False, original_exit_exception_wins=wins)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('completed')"])
    interrupt = KeyboardInterrupt('kill-time interrupt')
    original_wait = pool.worker_finished[0].wait
    waits = []

    def wait_with_interrupt():
        waits.append(None)
        if len(waits) == 1:
            raise interrupt
        return original_wait()

    monkeypatch.setattr(pool.worker_finished[0], 'wait', wait_with_interrupt)
    body_error = RuntimeError('body failed')
    try:
        future = pool.run(command)
        gate.wait()
        with pytest.raises(KeyboardInterrupt) as caught, pool:
            raise body_error

        assert len(waits) == 2
        assert caught.value is interrupt
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is body_error
        assert future.done.is_set()
        assert future.exception is None
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        if not pool.killed:
            gate.abort()
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_cleanup_error_below_py311_shapes_with_wins(monkeypatch, tmp_path, wins):
    """Shape the escape with a single (non-grouped) cleanup failure on Python <3.11.

    kill() wraps cleanup failures in an ExceptionGroup only on 3.11+; below that
    it raises the first failure bare. Forcing version_info below 3.11 exercises
    that branch: wins still decides whether the body exception or the cleanup
    failure leads, just with a plain OSError instead of a group.
    """
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    cleanup_error = OSError('cleanup failed')
    failure = RuntimeError('body failed')
    try:
        future = pool.run(command)
        future.wait()
        isolate = pool.creators[0].isolate
        close = isolate.kill

        def fail_close():
            close()
            raise cleanup_error

        monkeypatch.setattr(isolate, 'kill', fail_close)
        # Pretend to run below 3.11 so kill() raises the bare first cleanup error.
        monkeypatch.setattr(pool_module, 'sys', SimpleNamespace(version_info=(3, 10)))
        with pytest.raises(RuntimeError if wins else OSError) as caught, pool:
            raise failure

        cleanup = caught.value.__cause__ if wins else caught.value
        assert cleanup is cleanup_error
        if wins:
            assert caught.value is failure
        else:
            assert caught.value.__cause__ is failure
        assert future.exception is None
    finally:
        if not pool.killed:
            pool.kill()


def test_pool_exit_reads_exc_value_not_exc_type(tmp_path):
    """__exit__ keys the fast shutdown off exc_value, not exc_type.

    The guard changed from ``exc_type is not None`` to ``exc_value is not None``.
    A direct call with a type but no value (which a real ``with`` never produces)
    must therefore take the slow branch and drain the queued task instead of
    cancelling it — the one behaviour that distinguishes the two conditions.
    """
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('drained')"])
    try:
        future = pool.run(command)
        # exc_type set but exc_value None -> slow branch, queued work drains.
        assert pool.__exit__(ValueError, None, None) is None
        assert future.done.is_set()
        assert future.exception is None
        assert [result.stdout for result in future.results] == ['drained\n']
        assert pool.killed
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        if not pool.killed:
            pool.kill()


def test_pool_separates_retry_reset_error_from_final_cleanup_error(monkeypatch, tmp_path):
    """A retry-reset failure and a final cleanup failure travel separate channels.

    The first isolate loses its worker mid-run and fails to close: that reset
    error is delivered to the task's future, not to shutdown. The replacement
    isolate succeeds, but its own cleanup also fails at the final reset — that
    one surfaces from kill() as an ExceptionGroup. The two failures must not be
    conflated: the task future carries the retry error while kill() reports only
    the final cleanup error.
    """
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    execution_error = InfrastructureError('worker lost during execution')
    retry_error = OSError('retry cleanup failed')
    final_error = ValueError('final cleanup failed')
    acquisitions = []

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        acquisitions.append(isolate)
        run, close = isolate._run, isolate.kill
        first = len(acquisitions) == 1

        def execute(command, **run_options):
            if first:
                raise execution_error
            return run(command, **run_options)

        def close_isolate():
            close()
            if first:
                raise retry_error
            raise final_error

        monkeypatch.setattr(isolate, '_run', execute)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('next')"])
    pool = manager.pool(size=1, reuse=True, infrastructure_retries=1)
    try:
        failed = pool.run(command)
        following = pool.run(command)
        with pytest.raises(ExceptionGroup if sys.version_info >= (3, 11) else ValueError) as caught:
            pool.kill()

        assert failed.done.is_set()
        assert failed.exception is retry_error
        assert retry_error.__context__ is execution_error
        assert failed.results == []
        assert following.done.is_set()
        assert following.exception is None
        assert [result.stdout for result in following.results] == ['next\n']
        assert len(acquisitions) == 2
        if sys.version_info >= (3, 11):
            assert caught.value.exceptions == (final_error,)
        else:
            assert caught.value is final_error
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_worker_reset_base_exception_does_not_hang_shutdown(monkeypatch, tmp_path, wins):
    """A non-Exception cleanup failure must not wedge shutdown.

    reset() only catches Exception, so a KeyboardInterrupt raised while closing
    an isolate escapes the worker's cleanup bookkeeping instead of joining the
    ExceptionGroup. work()'s finally still sets the finished event, so kill()
    completes rather than hanging on a join, and the group carries only the
    Exception-typed cleanup failure from the other worker.
    """
    gate = Barrier(3, timeout=10)
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        gate.wait()
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=2, reuse=True, original_exit_exception_wins=wins)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('ok')"])
    exception_error = OSError('cleanup failed')
    base_error = KeyboardInterrupt('cleanup interrupted')
    try:
        futures = [pool.run(command) for _ in pool.threads]
        gate.wait()
        isolates = [creator.isolate for creator in pool.creators]
        for isolate, error in zip(isolates, (exception_error, base_error)):
            close = isolate.kill

            def close_isolate(original=close, failure=error):
                original()
                if failure is not None:
                    raise failure

            monkeypatch.setattr(isolate, 'kill', close_isolate)

        with pytest.raises(ExceptionGroup if sys.version_info >= (3, 11) else OSError) as caught:
            pool.kill()

        if sys.version_info >= (3, 11):
            assert caught.value.exceptions == (exception_error,)
        else:
            assert caught.value is exception_error
        for future in futures:
            assert future.done.is_set()
            assert future.exception is None
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('policy', [True, False])
@pytest.mark.parametrize('wins', [True, False])
def test_pool_run_many_exception_policy_independent_of_wins(monkeypatch, tmp_path, wins, policy):
    """run_many's per-task exception policy is decided by Future.wait, not by wins.

    wins only shapes what escapes __exit__ and never reaches the run_many loop, so
    a failing task surfaces identically for both wins values: policy=True re-raises
    the worker error, policy=False suppresses it (the failed task yields no
    results). Catching the error inside the body keeps the context exit normal, so
    any wins leaking into run_many here would be a regression.
    """
    worker_error = OSError('worker failed')

    def execute(*_args, **_kwargs):
        raise worker_error

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    with pool:
        if policy:
            with pytest.raises(OSError, match='worker failed') as caught:
                list(pool.run_many([command], exception=True))
            assert caught.value is worker_error
        else:
            assert list(pool.run_many([command], exception=False)) == [[]]


@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_body_error_during_infrastructure_retry(monkeypatch, tmp_path, wins):  # noqa: PLR0915
    """A retried task survives fast shutdown while wins shapes the body escape.

    The first attempt loses its isolate and is retried; the attempt is gated so
    the body can raise while the worker is still on the task. kill(fast=True)
    cancels the queued neighbour (which is what makes wins relevant) but waits
    for the inline task, so the retry completes and its success stays on the task
    future — a channel separate from the wins-shaped context escape.
    """
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    started, release = Event(), Event()
    acquisitions = []
    loss = InfrastructureError('worker lost during execution')
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('ok')"])

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        acquisitions.append(isolate)
        run = isolate._run
        first = len(acquisitions) == 1

        def execute(_command, **_run_options):
            if first:
                started.set()
                assert release.wait(10)
                raise loss
            return run(_command, **_run_options)

        monkeypatch.setattr(isolate, '_run', execute)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    pool = manager.pool(size=1, reuse=True, infrastructure_retries=1, original_exit_exception_wins=wins)
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    failure = RuntimeError('pool context body failed')
    fast_exit_message = 'The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.'
    expectation = pytest.raises(RuntimeError if wins else FastExitError)
    try:
        with expectation as caught, pool:
            retried = pool.run(command)
            assert started.wait(10)
            neighbour = pool.run(command)
            raise failure

        # The inline retried task finished successfully despite the fast shutdown.
        assert retried.done.is_set()
        assert retried.exception is None
        assert [result.stdout for result in retried.results] == ['ok\n']
        # The queued neighbour was cancelled, producing the FastExitError indicator.
        assert neighbour.done.is_set()
        assert isinstance(neighbour.exception, FastExitError)
        assert len(acquisitions) == 2
        if wins:
            assert caught.value is failure
            assert isinstance(caught.value.__cause__, FastExitError)
            assert str(caught.value.__cause__) == fast_exit_message
        else:
            assert caught.value.__cause__ is failure
            assert str(caught.value) == fast_exit_message
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
@pytest.mark.parametrize('reuse', [True, False])
def test_pool_context_body_error_after_exhausted_infrastructure_retries(monkeypatch, tmp_path, wins, reuse):
    """An exhausted retry budget leaves the last InfrastructureError on the task.

    Every attempt loses its isolate, so the budget is spent and the task future
    carries the final InfrastructureError. That task-level error is a separate
    channel from the context escape: fast shutdown cancels the queued neighbour
    (the FastExitError indicator wins shapes), but it never overwrites the
    exhausted task's own error.
    """
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    started, release = Event(), Event()
    attempts = []
    loss = InfrastructureError('worker lost during execution')
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('ok')"])

    def create_isolate(state, **options):
        isolate = original_get(state, **options)

        def execute(_command, **_run_options):
            attempts.append(None)
            if len(attempts) == 1:
                started.set()
                assert release.wait(10)
            raise loss

        monkeypatch.setattr(isolate, '_run', execute)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    pool = manager.pool(size=1, reuse=reuse, infrastructure_retries=1, original_exit_exception_wins=wins)
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    failure = RuntimeError('pool context body failed')
    fast_exit_message = 'The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.'
    expectation = pytest.raises(RuntimeError if wins else FastExitError)
    try:
        with expectation as caught, pool:
            exhausted = pool.run(command)
            assert started.wait(10)
            neighbour = pool.run(command)
            raise failure

        # The budget (infrastructure_retries + 1 attempts) was spent on the task.
        assert len(attempts) == 2
        assert exhausted.done.is_set()
        assert exhausted.exception is loss
        assert neighbour.done.is_set()
        assert isinstance(neighbour.exception, FastExitError)
        if wins:
            assert caught.value is failure
            assert isinstance(caught.value.__cause__, FastExitError)
        else:
            assert caught.value.__cause__ is failure
            assert str(caught.value) == fast_exit_message
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_body_error_with_reset_failure_during_retry(monkeypatch, tmp_path, wins):  # noqa: PLR0915
    """A reset failure during retry reaches the task, not the shutdown channel.

    The first attempt loses its isolate and its cleanup also fails, so reset()
    returns that failure and the task future carries it instead of the original
    InfrastructureError. This stays on the task channel while wins shapes the
    body escape; the queued neighbour is still cancelled by the fast shutdown.
    """
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    started, release = Event(), Event()
    acquisitions = []
    loss = InfrastructureError('worker lost during execution')
    reset_error = OSError('retry cleanup failed')
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('ok')"])

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        acquisitions.append(isolate)
        close = isolate.kill
        first = len(acquisitions) == 1

        def execute(_command, **_run_options):
            if first:
                started.set()
                assert release.wait(10)
            raise loss

        def close_isolate():
            close()
            if first:
                raise reset_error

        monkeypatch.setattr(isolate, '_run', execute)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    pool = manager.pool(size=1, reuse=True, infrastructure_retries=1, original_exit_exception_wins=wins)
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    failure = RuntimeError('pool context body failed')
    fast_exit_message = 'The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.'
    expectation = pytest.raises(RuntimeError if wins else FastExitError)
    try:
        with expectation as caught, pool:
            retried = pool.run(command)
            assert started.wait(10)
            neighbour = pool.run(command)
            raise failure

        # The reset failure (not the original loss) is what the task carries.
        assert retried.done.is_set()
        assert retried.exception is reset_error
        assert reset_error.__context__ is loss
        assert retried.results == []
        assert neighbour.done.is_set()
        assert isinstance(neighbour.exception, FastExitError)
        if wins:
            assert caught.value is failure
            assert isinstance(caught.value.__cause__, FastExitError)
        else:
            assert caught.value.__cause__ is failure
            assert str(caught.value) == fast_exit_message
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_exits_fast_over_queued_run_many_job(monkeypatch, tmp_path, wins):  # noqa: PLR0915
    """A run_many job still queued is cancelled by fast shutdown; wins shapes the escape.

    The worker is held by a blocking task, so run_many's first job stays queued
    while a consumer thread keeps run_many suspended on it. Once the job is
    submitted the body raises; kill(fast=True) cancels that queued job and the
    generator never reaches its second job. The consumer surfaces the
    FastExitError through its own policy, independent of wins, which only shapes
    the body escape.
    """
    started, release, submitted = Event(), Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    original_pool_run = pool.run

    def run_and_signal(series):
        future = original_pool_run(series)
        if series == first:
            submitted.set()
        return future

    monkeypatch.setattr(pool, 'run', run_and_signal)
    consumer_errors = []
    failure = RuntimeError('pool context body failed')
    fast_exit_message = 'The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.'
    expectation = pytest.raises(RuntimeError if wins else FastExitError)
    try:
        with expectation as caught, ThreadPoolExecutor(max_workers=1) as executor, pool:
            blocking_future = pool.run(blocking)
            assert started.wait(10)
            batches = pool.run_many([first, second])

            def consume():
                try:
                    for _results in batches:
                        pass
                except BaseException as error:  # noqa: BLE001
                    consumer_errors.append(error)

            consuming = executor.submit(consume)
            assert submitted.wait(10)
            raise failure

        consuming.result(timeout=10)
        # The queued run_many job was cancelled; the second job was never submitted.
        assert len(consumer_errors) == 1
        assert isinstance(consumer_errors[0], FastExitError)
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        if wins:
            assert caught.value is failure
            assert isinstance(caught.value.__cause__, FastExitError)
            assert str(caught.value.__cause__) == fast_exit_message
        else:
            assert caught.value.__cause__ is failure
            assert str(caught.value) == fast_exit_message
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('policy', [True, False])
@pytest.mark.parametrize('wins', [True, False])
def test_pool_run_many_suspended_generator_fast_exit_wins_policy(monkeypatch, tmp_path, wins, policy):  # noqa: PLR0915
    """A suspended run_many generator keeps its policy through fast shutdown.

    The consumer is blocked waiting on the first job when the body raises, so the
    job is still queued. Fast shutdown cancels it; the consumer's own ``exception``
    policy then decides what it sees — the error (policy=True) or a suppressed
    empty result (policy=False) — and wins never enters that decision, it only
    shapes the body escape.
    """
    started, release, submitted = Event(), Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    original_get_nowait = pool.queue.get_nowait

    def take_and_release():
        future = original_get_nowait()
        release.set()
        return future

    monkeypatch.setattr(pool.queue, 'get_nowait', take_and_release)
    original_pool_run = pool.run

    def run_and_signal(series):
        future = original_pool_run(series)
        if series == first:
            submitted.set()
        return future

    monkeypatch.setattr(pool, 'run', run_and_signal)
    consumer_output = []
    failure = RuntimeError('pool context body failed')
    expectation = pytest.raises(RuntimeError if wins else FastExitError)
    try:
        with expectation as caught, ThreadPoolExecutor(max_workers=1) as executor, pool:
            blocking_future = pool.run(blocking)
            assert started.wait(10)
            batches = pool.run_many([first, second], exception=policy)

            def consume():
                # A single pull: after the cancelled job the generator stays
                # suspended, so resuming it again would hit the killed pool.
                consumer_output.append(next(batches))

            consuming = executor.submit(consume)
            assert submitted.wait(10)
            raise failure

        if policy:
            with pytest.raises(FastExitError):
                consuming.result(timeout=10)
        else:
            consuming.result(timeout=10)
            assert consumer_output == [[]]
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        if wins:
            assert caught.value is failure
            assert isinstance(caught.value.__cause__, FastExitError)
        else:
            assert caught.value.__cause__ is failure
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_kill_fast_defers_keyboard_interrupt_during_drain(monkeypatch, tmp_path, wins):
    """A KeyboardInterrupt inside the fast drain restarts it and still cancels all.

    kill(fast=True) drains the queue with get_nowait; raising a KeyboardInterrupt
    partway through is caught and deferred, and the drain loop restarts, so every
    queued future is still cancelled. The interrupt is reported only after cleanup
    and joins finish, and wins shapes the body escape against it.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    interrupt = KeyboardInterrupt('interrupt during drain')
    original_get_nowait = pool.queue.get_nowait
    calls = []

    def get_nowait_with_interrupt():
        calls.append(None)
        if len(calls) == 2:
            release.set()
            raise interrupt
        return original_get_nowait()

    monkeypatch.setattr(pool.queue, 'get_nowait', get_nowait_with_interrupt)
    failure = RuntimeError('pool context body failed')
    expectation = pytest.raises(RuntimeError if wins else KeyboardInterrupt)
    try:
        with expectation as caught, pool:
            blocking_future = pool.run(blocking)
            assert started.wait(10)
            queued_futures = [pool.run(shell_join([python, '-c', f'print({n})'])) for n in range(2)]
            raise failure

        # The drain restarted after the interrupt, so both queued tasks were cancelled.
        assert len(calls) >= 3
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        for future in queued_futures:
            assert future.done.is_set()
            assert isinstance(future.exception, FastExitError)
        if wins:
            assert caught.value is failure
            assert caught.value.__cause__ is interrupt
        else:
            assert caught.value is interrupt
            assert caught.value.__cause__ is failure
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_class_mismatch_ignores_indicate_and_wins(monkeypatch, tmp_path, wins):
    """A non-matching class gate takes the slow branch, ignoring indicate and wins.

    exit_fast_if_exception=ValueError with a RuntimeError body does not match, so
    __exit__ runs the slow kill(): it drains the queued task instead of cancelling
    it and never reads indicate_fast_exit or original_exit_exception_wins. The body
    exception escapes unchanged for both wins values.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    original_run = LocalIsolate._run

    def execute(isolate, command, **options):
        if command == first:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = LocalManager(tmp_path, None).pool(
        size=1,
        reuse=True,
        exit_fast_if_exception=ValueError,
        indicate_fast_exit=RuntimeError,
        original_exit_exception_wins=wins,
    )
    failure = RuntimeError('body failed')
    expectation = pytest.raises(RuntimeError)
    try:
        with expectation as caught, pool:
            first_future = pool.run(first)
            assert started.wait(10)
            second_future = pool.run(second)
            release.set()
            raise failure

        assert caught.value is failure
        assert caught.value.__cause__ is None
        # The slow branch drained both tasks rather than cancelling the queued one.
        assert first_future.exception is None
        assert second_future.exception is None
        assert [result.stdout for result in second_future.results] == ['second\n']
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


def test_pool_kill_does_not_defer_system_exit(monkeypatch, tmp_path):
    """SystemExit escapes kill() at once, while KeyboardInterrupt is deferred.

    kill() catches only KeyboardInterrupt and re-raises it after cleanup and
    joins finish; any other BaseException propagates immediately, abandoning the
    wait/join loop with the worker still running. This pins that asymmetry: the
    worker is left alive rather than joined.
    """
    started, release = Event(), Event()
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        started.set()
        assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True)
    system_exit = SystemExit('exit during shutdown')

    def wait_with_system_exit():
        raise system_exit

    monkeypatch.setattr(pool.worker_finished[0], 'wait', wait_with_system_exit)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    try:
        pool.run(command)
        assert started.wait(10)
        with pytest.raises(SystemExit) as caught:
            pool.kill(fast=True)
        assert caught.value is system_exit
        # The join loop was abandoned with the worker still mid-flight.
        assert pool.threads[0].is_alive()
    finally:
        release.set()
        pool.threads[0].join(timeout=10)
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('entry', ['break', 'close'])
@pytest.mark.parametrize('wins', [True, False])
def test_pool_run_many_break_and_close_with_body_exception_wins(monkeypatch, tmp_path, wins, entry):
    """Breaking run_many then raising leaves wins nothing to shape.

    Both window tasks are already taken by workers, so the queue is empty when
    the body raises: kill(fast=True) cancels nothing and no indicator exists, so
    the body exception escapes unchanged for both wins values. The failing task's
    error stays on its own future, unread by the consumer.
    """
    fail_error = OSError('worker failed')
    original_run = LocalIsolate._run
    calls = []

    def execute(isolate, command, **options):
        calls.append(command)
        if 'fail' in command:
            raise fail_error
        return original_run(isolate, command, **options)

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = LocalManager(tmp_path, None).pool(size=2, reuse=True, original_exit_exception_wins=wins)
    python = Path(sys.executable).as_posix()
    good = shell_join([python, '-c', "print('good')"])
    fail = shell_join([python, '-c', "print('fail')"])
    body_error = RuntimeError('body failed')
    expectation = pytest.raises(RuntimeError)
    try:
        with expectation as caught, pool:
            batches = pool.run_many([good, fail])
            if entry == 'break':
                for results in batches:
                    assert [result.stdout for result in results] == ['good\n']
                    break
            else:
                next(batches)
                batches.close()
            raise body_error

        assert caught.value is body_error
        assert caught.value.__cause__ is None
        # Both window tasks ran; the failing one's error never reached the escape.
        assert len(calls) == 2
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_run_many_generator_fails_midway_wins(tmp_path, wins):
    """A task generator that fails midway makes its error the body exception.

    The generator yields one command and then raises; run_many submits that
    command and surfaces the generator error on the next pull. Nothing is dropped
    (the first task already finished), so there is no indicator and the generator
    error escapes unchanged for both wins values.
    """
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('ok')"])
    generator_error = RuntimeError('job source failed')

    def jobs():
        yield command
        raise generator_error

    expectation = pytest.raises(RuntimeError)
    with expectation as caught, pool:
        for results in pool.run_many(jobs()):
            assert [result.stdout for result in results] == ['ok\n']

    assert caught.value is generator_error
    assert caught.value.__cause__ is None


@pytest.mark.parametrize('failing', [2, 3], ids=['two-isolates', 'all-isolates'])
@pytest.mark.parametrize('wins', [True, False])
@pytest.mark.parametrize(
    ('use_context', 'body_fails'),
    [(False, False), (True, False), (True, True)],
    ids=['direct-kill', 'context-exit', 'context-body-error'],
)
def test_pool_kill_attempts_all_cleanup_and_reports_errors(monkeypatch, tmp_path, failing, wins, use_context, body_fails):  # noqa: PLR0913, PLR0915
    """Report every cleanup failure and shape the escape per original_exit_exception_wins.

    The barrier ensures that all three workers have created an isolate before
    shutdown begins; ``failing`` of them then raise after removing their
    directories. With original_exit_exception_wins (the default) a body error
    propagates and the collected cleanup failures become its cause; otherwise the
    cleanup failures propagate and the body error becomes their cause.
    """
    gate = Barrier(4, timeout=10)
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        gate.wait()
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=3, reuse=True, original_exit_exception_wins=wins)
    cleanup_errors = [
        InfrastructureError('first cleanup failed'),
        OSError('second cleanup failed'),
        ValueError('third cleanup failed'),
    ]
    failing_errors = tuple(cleanup_errors[:failing])
    body_error = RuntimeError('pool context body failed') if body_fails else None
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('finished')"])
    closed = []
    try:
        futures = [pool.run(command) for _ in pool.threads]
        gate.wait()
        isolates = [creator.isolate for creator in pool.creators]
        for isolate, error in zip(isolates, (*failing_errors, *(None,) * (3 - failing))):
            close = isolate.kill

            def close_isolate(original=close, current=isolate, failure=error):
                original()
                closed.append(current)
                if failure is not None:
                    raise failure

            monkeypatch.setattr(isolate, 'kill', close_isolate)

        body_wins = body_fails and wins
        expectation = pytest.raises(RuntimeError if body_wins else ExceptionGroup if sys.version_info >= (3, 11) else InfrastructureError)
        with expectation as caught, pool if use_context else nullcontext():
            if body_error is not None:
                raise body_error
            if not use_context:
                pool.kill()
    finally:
        if not pool.killed:
            gate.abort()
            pool.kill()

    cleanup = caught.value.__cause__ if body_wins else caught.value
    if body_wins:
        assert caught.value is body_error
    if sys.version_info >= (3, 11):
        assert cleanup.exceptions == failing_errors
        assert re.fullmatch(match('Failed to clean up pool isolates.'), cleanup.message) is not None
    else:
        assert cleanup is cleanup_errors[0]

    if body_fails:
        if wins:
            # body_error propagates; the cleanup failure is raised inside an except
            # block, so it becomes both the cause and the implicit context.
            assert caught.value.__cause__ is cleanup
            assert caught.value.__context__ is cleanup
        else:
            assert caught.value.__cause__ is body_error
            assert caught.value.__context__ is body_error
    else:
        assert caught.value.__context__ is None

    for isolate in isolates:
        assert closed.count(isolate) == 1
        assert not isolate.path.exists()
    for future in futures:
        assert future.done.is_set()
        assert future.exception is None
        assert [result.stdout for result in future.results] == ['finished\n']

    with pytest.raises(IsolatePoolKilledError, match=match(POOL_SUBMISSION_REJECTED_MESSAGE)):
        pool.run('command')
    with pytest.raises(CannotKillAgainError, match=match(POOL_SHUTDOWN_ALREADY_REQUESTED_MESSAGE)):
        pool.kill()


@pytest.mark.parametrize(
    ('wait_step', 'cleanup_error_type'),
    [
        *[(step, error) for step in ('queue', 'cleanup', 'thread') for error in (None, OSError)],
        pytest.param('blocked-cleanup', OSError, id='interrupt-while-another-worker-is-cleaning'),
    ],
)
def test_pool_kill_defers_keyboard_interrupt(monkeypatch, tmp_path, wait_step, cleanup_error_type):  # noqa: PLR0915
    """Finish all cleanup and joins before reporting the first interrupt and its cause.

    In the two-worker case, hold one cleanup across the interrupts and make
    the join probes verify that both workers finished cleaning before any join.
    """
    blocked_cleanup = wait_step == 'blocked-cleanup'
    size = 2 if blocked_cleanup else 1
    gate = Barrier(size + 1, timeout=10)
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        gate.wait()
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=size, reuse=True)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('completed')"])
    error = cleanup_error_type('cleanup failed') if cleanup_error_type is not None else None
    cleaning, release = Event(), Event()
    closed, joined, waits = [], [], []
    first_interrupt = KeyboardInterrupt('first interrupt')
    interrupts = [first_interrupt, KeyboardInterrupt('second interrupt')]

    try:
        futures = [pool.run(command) for _ in pool.threads]
        gate.wait()
        isolates = [creator.isolate for creator in pool.creators]
        for index, isolate in enumerate(isolates):
            native_close = isolate.kill

            def close_isolate(close=native_close, current=isolate, worker_index=index):
                if worker_index == 1:
                    cleaning.set()
                    assert release.wait(10)
                close()
                closed.append(current)
                if worker_index == 0 and error is not None:
                    raise error

            monkeypatch.setattr(isolate, 'kill', close_isolate)

        if blocked_cleanup:
            for worker in pool.threads:
                original_join = worker.join

                def join_after_cleanup(join=original_join, current=worker):
                    assert all(event.is_set() for event in pool.worker_finished)
                    join()
                    joined.append(current)

                monkeypatch.setattr(worker, 'join', join_after_cleanup)

        target, method = {
            'queue': (pool.queue, 'join'),
            'cleanup': (pool.worker_finished[0], 'wait'),
            'thread': (pool.threads[0], 'join'),
            'blocked-cleanup': (pool.worker_finished[-1], 'wait'),
        }[wait_step]
        wait = getattr(target, method)

        def wait_with_interruptions():
            if blocked_cleanup:
                assert cleaning.wait(10)
                assert not pool.worker_finished[-1].is_set()
            waits.append(None)
            if len(waits) <= len(interrupts):
                raise interrupts[len(waits) - 1]
            release.set()
            return wait()

        monkeypatch.setattr(target, method, wait_with_interruptions)
        with pytest.raises(KeyboardInterrupt) as caught:
            pool.kill()
    finally:
        release.set()
        if not pool.killed:
            gate.abort()
            pool.kill()

    assert caught.value is first_interrupt
    assert len(waits) == 3
    for future in futures:
        assert future.done.is_set()
        assert future.exception is None
        assert [result.stdout for result in future.results] == ['completed\n']
    assert all(not worker.is_alive() for worker in pool.threads)
    for isolate in isolates:
        assert closed.count(isolate) == 1
        assert not isolate.path.exists()
    if blocked_cleanup:
        assert joined == pool.threads
    cause = caught.value.__cause__
    if error is not None and sys.version_info >= (3, 11):
        assert isinstance(cause, ExceptionGroup)
        assert cause.exceptions == (error,)
    else:
        assert cause is error

    with pytest.raises(IsolatePoolKilledError, match=match(POOL_SUBMISSION_REJECTED_MESSAGE)):
        pool.run('command')
    with pytest.raises(CannotKillAgainError, match=match(POOL_SHUTDOWN_ALREADY_REQUESTED_MESSAGE)):
        pool.kill()


def test_pool_reports_cleanup_error_during_retry(monkeypatch, tmp_path):
    """Report a failed reset to its task and replace the discarded isolate for the next task."""
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    execution_error = InfrastructureError('worker lost during execution')
    cleanup_error = OSError('retry cleanup failed')
    acquisitions, closed = [], []

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        acquisitions.append(isolate)
        close = isolate.kill
        first = len(acquisitions) == 1

        def lost_worker(_command, **_options):
            raise execution_error

        def close_isolate():
            close()
            closed.append(isolate)
            if first:
                raise cleanup_error

        if first:
            monkeypatch.setattr(isolate, '_run', lost_worker)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('next')"])

    pool = manager.pool(size=1, reuse=True, infrastructure_retries=1)
    try:
        future = pool.run(command)
        following = pool.run(command)
    finally:
        pool.kill()

    assert future.done.is_set()
    assert future.exception is cleanup_error
    assert cleanup_error.__context__ is execution_error
    assert future.results == []
    assert following.done.is_set()
    assert following.exception is None
    assert [result.stdout for result in following.results] == ['next\n']
    assert len(acquisitions) == 2
    assert acquisitions[0].path != acquisitions[1].path
    assert closed == acquisitions
    assert all(not isolate.path.exists() for isolate in acquisitions)


@pytest.mark.parametrize(
    ('method', 'labels'),
    [('run', ('command',)), ('chain', ('command',)), ('chain', ('prepare', 'command'))],
)
def test_pool_dispatches_commands_and_series(monkeypatch, tmp_path, method, labels):
    """Keep the input shape and delegate through the plugin with a single retry budget."""
    manager = LocalManager(tmp_path, None)
    commands = tuple(shell_join([Path(sys.executable).as_posix(), '-c', f'print({label!r})']) for label in labels)
    series = commands[0] if method == 'run' else list(commands)
    calls, results = [], []
    for name in ('run', 'chain'):
        original = getattr(manager, name)

        def execute(*commands, operation=name, run=original, **options):
            calls.append((operation, commands, options))
            result = run(*commands, **options)
            results.extend([result] if operation == 'run' else result)
            return result

        monkeypatch.setattr(manager, name, execute)

    pool = manager.pool(size=1, reuse=False, state=b'snapshot')
    try:
        future = pool.run(series)
    finally:
        pool.kill()

    assert future.series == series
    if isinstance(series, list):
        assert future.series is not series
    assert future.done.is_set()
    assert future.exception is None
    assert [result.stdout for result in future.results] == [f'{label}\n' for label in labels]
    assert future.results == results
    assert all(actual is expected for actual, expected in zip(future.results, results))
    [(operation, submitted, options)] = calls
    assert operation == method
    assert submitted == commands
    assert isinstance(options['token'], DefaultToken)
    assert options == {'token': options['token'], 'exception': False, 'infrastructure_retries': 0, 'state': b'snapshot'}


@pytest.mark.parametrize('close_early', [False, True], ids=['exhaust-input', 'close-early'])
def test_pool_run_many_submits_lazily_and_yields_in_order(tmp_path, close_early):
    """Keep a bounded window on each read and finish accepted jobs after the caller stops.

    The source waits for the first command's marker before yielding the second job.
    Each command writes a marker to a dedicated directory, since subprocess
    coverage also writes files in the working directory.
    """
    markers = tmp_path / 'markers'
    markers.mkdir()
    executable = Path(sys.executable).as_posix()
    labels = [('first',), ('prepare', 'test'), ('third',), ('fourth',), ('fifth',), ('sixth',)]
    commands = [
        shell_join([executable, '-c', f'from pathlib import Path; Path({markers.name!r}, {label!r}).touch(); print({label!r})'])
        for group in labels
        for label in group
    ]
    series = [commands[0], commands[1:3], *commands[3:]]
    consumed = []
    size = 2
    read_count = 3 if close_early else len(series)
    pool = LocalManager(tmp_path, None).pool(size=size, reuse=True)

    def jobs():
        for index, job in enumerate(series):
            if index == 1:
                pool.queue.join()
                assert (markers / 'first').is_file()
            consumed.append(job)
            yield job

    try:
        results = pool.run_many(jobs())
        assert consumed == []
        for index, group in enumerate(labels[:read_count]):
            assert [result.stdout for result in next(results)] == [f'{label}\n' for label in group]
            assert consumed == series[:index + size]

        if close_early:
            results.close()
        else:
            assert list(results) == []

        pool.queue.join()
        accepted = read_count + size - 1
        assert consumed == series[:accepted]
        assert {path.name for path in markers.iterdir()} == {label for group in labels[:accepted] for label in group}

        again = shell_join([executable, '-c', 'print("again")'])
        assert [[result.stdout for result in group] for group in pool.run_many([again])] == [['again\n']]
    finally:
        pool.kill()


def test_pool_context_manager_finishes_admitted_jobs_after_batch_break(tmp_path):
    """Finish admitted jobs on context exit after a break and leave later jobs unread.

    Each command records its isolate directory outside the isolate so the test
    can check both which jobs ran and whether their isolates were cleaned up.
    """
    executable = Path(sys.executable).as_posix()
    markers = [tmp_path / label for label in ('first', 'second', 'third')]
    commands = [
        shell_join([
            executable, '-c',
            f'from pathlib import Path; Path({marker.as_posix()!r}).write_text(str(Path.cwd()), encoding="utf-8"); print({marker.name!r})',
        ])
        for marker in markers
    ]
    jobs = iter(commands)
    pool = DirectoriesManager(tmp_path).pool(size=2, reuse=True)

    try:
        with pool as entered:
            for results in entered.run_many(jobs):
                assert [result.stdout for result in results] == ['first\n']
                break
            else:
                pytest.fail('The batch did not yield its first result.')

        assert pool.killed
        assert all(not thread.is_alive() for thread in pool.threads)
        assert list(jobs) == commands[2:]
        assert {path.name for path in tmp_path.iterdir()} == {'first', 'second'}
        for marker in markers[:2]:
            assert not Path(marker.read_text(encoding='utf-8')).exists()
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('count', [0, 1, 2], ids=['empty', 'short', 'exact-window'])
def test_pool_run_many_returns_every_result_at_window_boundaries(tmp_path, count):
    """Yield one result list per job when a ready batch is empty, short or fills the window exactly."""
    executable = Path(sys.executable).as_posix()
    jobs = [shell_join([executable, '-c', f'print({index})']) for index in range(count)]
    pool = LocalManager(tmp_path, None).pool(size=2, reuse=True)

    try:
        assert [[result.stdout for result in group] for group in pool.run_many(jobs)] == [
            [f'{index}\n'] for index in range(count)
        ]
    finally:
        pool.kill()


@pytest.mark.parametrize('second_fails', [False, True], ids=['later-result', 'later-error'])
def test_pool_run_many_waits_for_input_order_when_second_task_finishes_first(tmp_path, second_fails):
    """Wait for the first job even when the second already has a result or an error.

    Keep the first worker blocked. Completing a probe submitted after the second
    worker starts proves that the second worker has published its outcome.
    """
    executable = Path(sys.executable).as_posix()
    first = shell_join([executable, '-c', 'print("first")'])
    second = shell_join([executable, '-c', 'print("second")'])
    probe_command = shell_join([executable, '-c', 'pass'])
    first_started, second_started, release_first = Event(), Event(), Event()
    failure = RuntimeError('second task failed') if second_fails else None

    class ControlledManager(LocalManager):
        def run(self, command, **options):
            if command == first:
                first_started.set()
                assert release_first.wait(10)
            if command == second:
                second_started.set()
                if failure is not None:
                    raise failure
            return super().run(command, **options)

    pool = ControlledManager(tmp_path, None).pool(size=2, reuse=False)
    results = pool.run_many([first, second])
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            first_result = executor.submit(next, results)
            try:
                assert first_started.wait(10)
                assert second_started.wait(10)
                probe = pool.run(probe_command)
                assert probe.done.wait(10)
                assert probe.wait()[0].success
                with pytest.raises(FutureTimeoutError):
                    first_result.result(timeout=0.1)
            finally:
                release_first.set()
            assert [result.stdout for result in first_result.result(timeout=10)] == ['first\n']

        if failure is None:
            assert [result.stdout for result in next(results)] == ['second\n']
        else:
            with pytest.raises(RuntimeError, match=match('second task failed')) as caught:
                next(results)
            assert caught.value is failure
        assert list(results) == []
    finally:
        pool.kill()


@pytest.mark.parametrize('size', [1, 2], ids=['full-window', 'drain'])
def test_pool_run_many_propagates_task_exception(tmp_path, size):
    """Raise a worker's preparation error while yielding from a full or partially filled window."""
    executable = Path(sys.executable).as_posix()
    prepare = shell_join([executable, '-c', 'raise SystemExit(7)'])
    command = shell_join([executable, '-c', 'pass'])
    pool = LocalManager(tmp_path, None, prepare=[prepare]).pool(size=size, reuse=True)

    try:
        with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)):
            next(pool.run_many([command]))
    finally:
        pool.kill()


@pytest.mark.parametrize('size', [1, 3], ids=['full-window', 'drain'])
@pytest.mark.parametrize('as_series', [False, True], ids=['single', 'series'])
@pytest.mark.parametrize('failed', [False, True], ids=['command-result', 'worker-error'])
@pytest.mark.parametrize(
    'policy', ['default', 'true', 'false', 'class', 'empty-instance', 'instance', 'base-class', 'base-instance'],
)
def test_pool_run_many_applies_exception_policy(tmp_path, size, as_series, failed, policy):
    """Honor each exception policy and continue after suppressed failures.

    The target job sits between two successes. It is yielded from the full
    window at size one and while draining at size three. A nonzero command
    result lets us check that the policy applies only to worker exceptions.
    """
    executable = Path(sys.executable).as_posix()
    before = shell_join([executable, '-c', 'print("before")'])
    prepare = shell_join([executable, '-c', 'print("prepared")'])
    target = shell_join([executable, '-c', 'print("target"); raise SystemExit(7)'])
    after = shell_join([executable, '-c', 'print("after")'])
    job = [prepare, target] if as_series else target
    error_type = SystemExit if as_series else RuntimeError
    failure = error_type('worker failed') if failed else None
    options = {
        'default': {},
        'true': {'exception': True},
        'false': {'exception': False},
        'class': {'exception': ValueError},
        'empty-instance': {'exception': ValueError()},
        'instance': {'exception': ValueError('replacement')},
        'base-class': {'exception': SystemExit},
        'base-instance': {'exception': SystemExit('replacement')},
    }[policy]

    class FailingIsolate(LocalIsolate):
        def _run(self, command, **options):
            if command == target and failure is not None:
                raise failure
            return super()._run(command, **options)

    class FailingManager(LocalManager):
        def _get(self, _state, **_options):
            return FailingIsolate(self.lock, self.path, manager=self)

    pool = FailingManager(tmp_path, None).pool(size=size, reuse=True)
    try:
        results = pool.run_many([before, job, after], **options)
        assert [result.stdout for result in next(results)] == ['before\n']

        if failure is None:
            expected = [(True, 0, 'prepared\n')] if as_series else []
            expected.append((False, 7, 'target\n'))
            assert [(result.success, result.returncode, result.stdout) for result in next(results)] == expected
            assert [result.stdout for result in next(results)] == ['after\n']
        elif policy == 'false':
            assert next(results) == []
            assert [result.stdout for result in next(results)] == ['after\n']
        elif policy in ('default', 'true'):
            with pytest.raises(error_type, match=match('worker failed')) as caught:
                next(results)
            assert caught.value is failure
        else:
            replacement = options['exception']
            if isinstance(replacement, BaseException):
                expected_type = type(replacement)
                message = str(replacement)
            else:
                expected_type = replacement
                message = f'An error occurred while executing the command series {job!r}.'
            with pytest.raises(expected_type, match=match(message)) as caught:
                next(results)
            assert type(caught.value) is expected_type
            assert caught.value.__cause__ is failure
            if isinstance(replacement, BaseException):
                assert caught.value is replacement
        assert list(results) == []
    finally:
        pool.kill()


@pytest.mark.parametrize('reuse', [True, False])
@pytest.mark.parametrize('series', ['command', ['prepare', 'command']], ids=['single', 'chain'])
@pytest.mark.parametrize(
    'outcome',
    [
        pytest.param((InfrastructureError, 2, True), id='recovers-on-last-attempt'),
        pytest.param((InfrastructureError, 3, False), id='exhausts-pool-budget'),
        pytest.param((OSError, 1, False), id='ordinary-error'),
    ],
)
def test_pool_retries_isolate_acquisition(monkeypatch, tmp_path, reuse, series, outcome):
    """Use one acquisition retry budget and deliver the last error or the eventual result."""
    error_type, failure_count, recovers = outcome
    method = 'run' if isinstance(series, str) else 'chain'
    labels = (series,) if isinstance(series, str) else tuple(series)
    commands = tuple(shell_join([Path(sys.executable).as_posix(), '-c', f'print({label!r})']) for label in labels)
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    snapshot = manager.read()
    errors = [error_type(f'acquisition failed on attempt {index + 1}') for index in range(failure_count)]
    attempts, created, executions, closed = [], [], [], []

    def create_isolate(state, **options):
        attempt = len(attempts)
        attempts.append((state, options['token']))
        if attempt < failure_count:
            raise errors[attempt]
        isolate = original_get(state, **options)
        created.append(isolate)
        execute, close = getattr(isolate, method), isolate.kill

        def do_execute(*commands, **run_options):
            result = execute(*commands, **run_options)
            executions.append((commands, run_options, result))
            return result

        def close_isolate():
            close()
            closed.append(isolate)

        monkeypatch.setattr(isolate, method, do_execute)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)

    pool = manager.pool(size=1, reuse=reuse, state=snapshot, infrastructure_retries=2)
    try:
        future = pool.run(commands[0] if method == 'run' else list(commands))
    finally:
        pool.kill()

    assert future.done.is_set()
    assert [state for state, _ in attempts] == [snapshot] * (failure_count + int(recovers))
    if recovers:
        assert future.exception is None
        assert [result.stdout for result in future.results] == [f'{label}\n' for label in labels]
        [(executed, options, result)] = executions
        expected = [result] if method == 'run' else result
        assert all(actual is original for actual, original in zip(future.results, expected))
        assert executed == commands
        assert options == ({} if reuse else {'token': attempts[-1][1], 'exception': False})
        [isolate] = created
        assert closed == [isolate]
        assert not isolate.path.exists()
    else:
        assert future.exception is errors[-1]
        assert future.results == []
        assert created == executions == closed == []


@pytest.mark.parametrize(('reuse', 'isolate_count'), [(True, 2), (False, 4)])
def test_pool_runs_parallel_jobs_with_expected_reuse(monkeypatch, tmp_path, reuse, isolate_count):  # noqa: PLR0915
    """Run two waves on real directories and observe per-worker reuse and cleanup.

    Events gate the jobs at the subprocess boundary. The package command records
    an installation marker locally so the real install path needs no package index.
    """
    python = Path(sys.executable).as_posix()
    prepare = shell_join([python, '-c', "with open('setup', 'a') as log: print('prepared', file=log)"])
    install = shell_join([python, '-c', "with open('setup', 'a') as log: print('installed', file=log)"])
    labels = ('first', 'second', 'third', 'fourth')
    commands = {shell_join([python, '-c', f'print({label!r})']): label for label in labels}
    started = {label: Event() for label in labels}
    release = {label: Event() for label in labels}
    executions = {}
    attempts, snapshots, acquisitions, closed = [], [], [], []
    manager = DirectoriesManager(tmp_path, packages=['dependency'], prepare=[prepare])
    original_read, original_get = manager.read, manager._get
    original_run, original_close = DirectoriesIsolate._run, DirectoriesIsolate.kill

    def read_state():
        snapshot = original_read()
        snapshots.append(snapshot)
        return snapshot

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        acquisitions.append((isolate, state))
        return isolate

    def execute(isolate, command, **options):
        if command == 'pip install dependency':
            return original_run(isolate, install, **options)
        if command == prepare:
            return original_run(isolate, command, **options)

        label = commands[command]
        attempts.append(label)
        marker = isolate.path / 'setup'
        history = marker.read_text() if marker.exists() else ''
        executions[label] = (current_thread(), isolate, history)
        started[label].set()
        assert release[label].wait(10)
        return original_run(isolate, command, **options)

    def close(isolate):
        original_close(isolate)
        closed.append(isolate)

    monkeypatch.setattr(manager, 'read', read_state)
    monkeypatch.setattr(manager, '_get', create_isolate)
    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    monkeypatch.setattr(DirectoriesIsolate, 'kill', close)
    pool = manager.pool(size=2, reuse=reuse)
    try:
        futures = [pool.run(command) for command in commands]
        assert started['first'].wait(10)
        assert started['second'].wait(10)
        assert not started['third'].is_set()
        assert not started['fourth'].is_set()
        assert all(not future.done.is_set() for future in futures)

        for previous, following in (('second', 'third'), ('first', 'fourth')):
            release[previous].set()
            assert started[following].wait(10)
            assert executions[previous][1].path.exists() is reuse
            assert executions[following][1].path.exists()
    finally:
        for signal in release.values():
            signal.set()
        pool.kill()

    assert len(pool.threads) == 2
    assert all(not thread.is_alive() for thread in pool.threads)
    assert executions['first'][0] is executions['fourth'][0]
    assert executions['second'][0] is executions['third'][0]
    assert executions['first'][0] is not executions['second'][0]
    assert executions['first'][1] is not executions['second'][1]
    assert (executions['first'][1] is executions['fourth'][1]) is reuse
    assert (executions['second'][1] is executions['third'][1]) is reuse
    assert len(snapshots) == 1
    assert [state for _, state in acquisitions] == snapshots * isolate_count
    assert sorted(attempts) == sorted(labels)
    assert all(history == 'installed\nprepared\n' for _, _, history in executions.values())
    for isolate, _ in acquisitions:
        assert not isolate.path.exists()
        assert closed.count(isolate) == 1
    for label, future in zip(labels, futures):
        assert future.done.is_set()
        assert future.exception is None
        assert len(future.results) == 1
        assert future.results[0].success
        assert future.results[0].stdout == f'{label}\n'


@pytest.mark.parametrize('reuse', [True, False])
@pytest.mark.parametrize('source', ['captured', 'explicit-tar', 'empty-bytes', 'opaque-bytes'])
def test_pool_uses_initial_snapshot(monkeypatch, tmp_path, reuse, source):
    """Restore the original snapshot for later jobs and for a replacement after a loss.

    Directories verifies restored file content. Local accepts opaque state, so it
    also lets us check that explicit empty or non-tar bytes reach the plugin as-is.
    """
    contents = tmp_path / 'value'
    contents.write_text('original')
    directories = source in ('captured', 'explicit-tar')
    manager = DirectoriesManager(tmp_path) if directories else LocalManager(tmp_path, None)
    code = "from pathlib import Path; print(Path('value').read_text())" if directories else "print('local')"
    command = shell_join([Path(sys.executable).as_posix(), '-c', code])
    state = {
        'captured': None,
        'explicit-tar': manager.read() if source == 'explicit-tar' else None,
        'empty-bytes': b'',
        'opaque-bytes': b'\x00\xff',
    }[source]
    original_read, original_get = manager.read, manager._get
    reads, acquisitions, executions, closed = [], [], [], []
    failure = InfrastructureError('worker became unavailable')

    def read_state():
        snapshot = original_read()
        reads.append(snapshot)
        return snapshot

    def create_isolate(snapshot, **options):
        isolate = original_get(snapshot, **options)
        acquisitions.append((isolate, snapshot))
        run, close = isolate._run, isolate.kill

        def execute(command, **run_options):
            executions.append(isolate)
            if len(executions) == 2:
                raise failure
            return run(command, **run_options)

        def close_isolate():
            close()
            closed.append(isolate)

        monkeypatch.setattr(isolate, '_run', execute)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, 'read', read_state)
    monkeypatch.setattr(manager, '_get', create_isolate)
    pool = manager.pool(size=1, reuse=reuse, state=state, infrastructure_retries=1)
    try:
        assert len(reads) == (1 if state is None else 0)
        assert acquisitions == []
        contents.write_text('changed')
        first = pool.run(command)
        second = pool.run(command)
    finally:
        pool.kill()

    assert len(reads) == (1 if state is None else 0)
    snapshot = reads[0] if state is None else state
    assert [actual for _, actual in acquisitions] == [snapshot] * (2 if reuse else 3)
    expected = 'original\n' if directories else 'local\n'
    for future in (first, second):
        assert future.done.is_set()
        assert future.exception is None
        assert [result.stdout for result in future.results] == [expected]
        assert future.results[0].success
    for isolate, _ in acquisitions:
        assert closed.count(isolate) == 1
        if directories:
            assert not isolate.path.exists()


def test_pool_copies_queued_series(monkeypatch, tmp_path):
    """Keep a queued series stable while the caller changes its original list."""
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('first')"])
    commands = [shell_join([python, '-c', f'print({label!r})']) for label in ('A', 'B')]
    original_commands = commands.copy()
    manager = LocalManager(tmp_path, None)
    started, release = Event(), Event()
    original_run = LocalIsolate._run
    actual_commands, completed = [], []

    def execute(isolate, command, **options):
        actual_commands.append(command)
        if command == blocking:
            started.set()
            assert release.wait(10)
        result = original_run(isolate, command, **options)
        completed.append(result)
        return result

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = manager.pool(size=1, reuse=True)
    try:
        first = pool.run(blocking)
        assert started.wait(10)
        queued = pool.run(commands)
        commands[:] = [shell_join([python, '-c', "print('changed')"])]

        assert queued.series == original_commands
        assert not queued.done.is_set()
        assert queued.exception is None
        assert queued.results == []
        assert first.results is not queued.results
        assert actual_commands == [blocking]
    finally:
        release.set()
        pool.kill()

    assert actual_commands == [blocking, *original_commands]
    assert first.done.is_set()
    assert first.exception is None
    assert first.results[0] is completed[0]
    assert queued.done.is_set()
    assert queued.exception is None
    assert [result.stdout for result in queued.results] == ['A\n', 'B\n']
    assert all(actual is expected for actual, expected in zip(queued.results, completed[1:]))


@pytest.mark.parametrize('shutdown', [False, True], ids=['open', 'shutdown-after-submit'])
def test_pool_rechecks_queue_after_empty(monkeypatch, tmp_path, shutdown):
    """Run a real command after a delayed Empty, including while shutdown drains the queue."""
    command = shell_join([
        Path(sys.executable).as_posix(), '-c',
        "from pathlib import Path; p = Path('executions'); p.write_text((p.read_text() if p.exists() else '') + 'run' + chr(10)); print('completed')",
    ])
    manager = LocalManager(tmp_path, None)
    pool = manager.pool(size=1, reuse=True)
    empty, deliver, draining, acknowledged = Event(), Event(), Event(), Event()
    get, join, task_done = pool.queue.get, pool.queue.join, pool.queue.task_done

    def get_with_delayed_empty(**options):
        if empty.is_set():
            return get(**options)
        try:
            return get(block=False)
        except Empty:
            empty.set()
            assert deliver.wait(10)
            raise

    def acknowledge_task():
        task_done()
        acknowledged.set()

    def wait_for_drain():
        draining.set()
        if pool.queue.unfinished_tasks:
            assert acknowledged.wait(10)
        join()

    monkeypatch.setattr(pool.queue, 'get', get_with_delayed_empty)
    monkeypatch.setattr(pool.queue, 'task_done', acknowledge_task)
    monkeypatch.setattr(pool.queue, 'join', wait_for_drain)
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            assert empty.wait(10)
            future = pool.run(command)
            if shutdown:
                stopping = executor.submit(pool.kill)
                assert draining.wait(10)
            deliver.set()
            assert acknowledged.wait(10)
            if shutdown:
                stopping.result(timeout=10)
        finally:
            deliver.set()
            if not pool.killed:
                pool.kill()

    assert future.done.is_set()
    assert future.exception is None
    assert [result.stdout for result in future.results] == ['completed\n']
    assert (tmp_path / 'executions').read_text() == 'run\n'
    assert not pool.threads[0].is_alive()


def test_pool_waits_on_an_empty_queue_without_polling(monkeypatch, tmp_path):
    """Keep an idle worker in a bounded blocking read until it receives a real command."""
    jobs = Queue()
    get = jobs.get
    first_read = Event()
    requests = []

    def receive(block=True, timeout=None):
        if not requests:
            requests.append((block, timeout))
            first_read.set()
        if block and timeout is None:
            # Keep shutdown possible if a regression makes the read unbounded.
            raise Empty
        return get(block=block, timeout=timeout)

    monkeypatch.setattr(jobs, 'get', receive)
    monkeypatch.setattr(pool_module, 'Queue', lambda: jobs)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('ready')"])
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True)
    try:
        assert first_read.wait(10)
        [(blocking, timeout)] = requests
        assert blocking is True
        assert timeout is not None
        assert timeout > 0
        future = pool.run(command)
    finally:
        pool.kill()

    assert future.done.is_set()
    assert future.exception is None
    assert [result.stdout for result in future.results] == ['ready\n']


def test_pool_closes_isolate_on_its_owning_worker(monkeypatch, tmp_path):
    """Clean up a thread-bound plugin resource on the worker that created it."""
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    opened, closed = [], []

    def open_isolate(state, **options):
        isolate = original_get(state, **options)
        connection = connect(':memory:')
        close = isolate.kill
        opened.append((isolate, current_thread()))

        def close_isolate():
            try:
                connection.close()
            finally:
                close()
            closed.append((isolate, current_thread()))

        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', open_isolate)
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('completed')"])
    pool = manager.pool(size=1, reuse=True)
    try:
        future = pool.run(command)
    finally:
        pool.kill()

    assert future.done.is_set()
    assert future.exception is None
    assert [result.stdout for result in future.results] == ['completed\n']
    [(isolate, owner)] = opened
    assert owner is pool.threads[0]
    assert closed == [(isolate, owner)]
    assert not isolate.path.exists()


def test_pool_accepts_job_atomically_with_shutdown(monkeypatch, tmp_path):
    """Enqueue the returned future under the admission lock before shutdown drains it."""
    command = shell_join([
        Path(sys.executable).as_posix(), '-c',
        "from pathlib import Path; p = Path('executions'); p.write_text((p.read_text() if p.exists() else '') + 'run' + chr(10)); print('completed')",
    ])
    manager = LocalManager(tmp_path, None)
    pool = manager.pool(size=1, reuse=True)
    trace = LockTraceWrapper(pool.lock)
    monkeypatch.setattr(pool, 'lock', trace)
    putting, release_put, stopping = Event(), Event(), Event()
    put, join = pool.queue.put, pool.queue.join
    accepted = []

    def slow_put(task):
        trace.notify('enqueue-future')
        putting.set()
        assert release_put.wait(10)
        put(task)
        trace.notify('enqueue-future')
        accepted.append(task)

    def drain_after_enqueue():
        assert accepted
        join()

    def stop():
        stopping.set()
        pool.kill()

    monkeypatch.setattr(pool.queue, 'put', slow_put)
    monkeypatch.setattr(pool.queue, 'join', drain_after_enqueue)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            admission = executor.submit(pool.run, command)
            try:
                assert putting.wait(10)
                assert trace.was_event_locked('enqueue-future')
                shutdown = executor.submit(stop)
                assert stopping.wait(10)
            finally:
                release_put.set()
            future = admission.result(timeout=10)
            shutdown.result(timeout=10)
    finally:
        if not pool.killed:
            monkeypatch.setattr(pool.queue, 'join', join)
            pool.kill()

    assert trace.was_event_locked('enqueue-future')
    assert len(accepted) == 1
    assert accepted[0] is future
    assert future.done.is_set()
    assert future.exception is None
    assert [result.stdout for result in future.results] == ['completed\n']
    assert (tmp_path / 'executions').read_text() == 'run\n'
    assert not pool.threads[0].is_alive()


@pytest.mark.parametrize('reuse', [True, False])
@pytest.mark.parametrize('series', ['command', ['A', 'B', 'C']], ids=['single', 'chain'])
@pytest.mark.parametrize('recovers', [True, False], ids=['recovers', 'exhausts'])
def test_pool_retries_running_task(monkeypatch, tmp_path, reuse, series, recovers):  # noqa: PLR0915
    """Replay real commands on a fresh directory and give each task a separate retry budget."""
    python = Path(sys.executable).as_posix()
    labels = [series] if isinstance(series, str) else series
    commands = [shell_join([python, '-c', f'print({label!r})']) for label in labels]
    next_command = shell_join([python, '-c', "print('next task')"])
    first_error = InfrastructureError('first attempt failed')
    last_error = InfrastructureError('last attempt failed')
    next_error = InfrastructureError('next task lost its first isolate')
    faults = [first_error, None if recovers else last_error, next_error, None]
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    snapshot = manager.read()
    acquisitions, executions, results, lifecycle = [], [], [], []

    def create_isolate(state, **options):
        attempt = len(acquisitions)
        error = faults[attempt]
        isolate = original_get(state, **options)
        acquisitions.append((isolate, state))
        executions.append([])
        results.append([])
        lifecycle.append(('open', isolate))
        run, close = isolate._run, isolate.kill
        failure_command = commands[min(1, len(commands) - 1)] if attempt < 2 else next_command

        def execute(command, **run_options):
            executions[attempt].append(command)
            if error is not None and command == failure_command:
                raise error
            result = run(command, **run_options)
            results[attempt].append(result)
            return result

        def close_isolate():
            close()
            lifecycle.append(('close', isolate))

        monkeypatch.setattr(isolate, '_run', execute)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    pool = manager.pool(size=1, reuse=reuse, state=snapshot, infrastructure_retries=1)
    try:
        future = pool.run(commands[0] if isinstance(series, str) else commands)
        if not recovers:
            following = pool.run(next_command)
    finally:
        pool.kill()

    assert future.done.is_set()
    assert executions[0] == commands[:2]
    assert executions[1] == (commands if recovers else commands[:2])
    if recovers:
        assert future.exception is None
        assert [result.stdout for result in future.results] == [f'{label}\n' for label in labels]
        assert all(actual is expected for actual, expected in zip(future.results, results[1]))
    else:
        assert future.exception is last_error
        assert future.results == []
        assert following.done.is_set()
        assert following.exception is None
        assert [result.stdout for result in following.results] == ['next task\n']
        assert following.results[0] is results[3][0]
    assert [state for _, state in acquisitions] == [snapshot] * (2 if recovers else 4)
    assert lifecycle == [(operation, isolate) for isolate, _ in acquisitions for operation in ('open', 'close')]
    assert all(not isolate.path.exists() for isolate, _ in acquisitions)


@pytest.mark.parametrize('reuse', [True, False])
@pytest.mark.parametrize('error_type', [None, ThrongError, OSError, KeyboardInterrupt, SystemExit])
def test_pool_publishes_task_outcome(monkeypatch, tmp_path, reuse, error_type):  # noqa: PLR0915
    """Publish real results or the original error and keep the worker available without replaying a finished task."""
    python = Path(sys.executable).as_posix()
    first_command = shell_join([python, '-c', "import sys; print('output'); print('diagnostic', file=sys.stderr); sys.exit(7)"])
    second_command = shell_join([python, '-c', "print('second')"])
    next_command = shell_join([python, '-c', "print('next')"])
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    failure = None if error_type is None else error_type('command failed')
    acquired, attempts, returned, closed = [], [], {}, []

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        acquired.append(isolate)
        run, close = isolate._run, isolate.kill

        def execute(command, **run_options):
            assert all(previous_command != command for _, previous_command in attempts), 'The pool replayed a terminal task.'
            attempts.append((isolate, command))
            if command == first_command and failure is not None:
                raise failure
            result = run(command, **run_options)
            returned[command] = result
            return result

        def close_isolate():
            close()
            closed.append(isolate)

        monkeypatch.setattr(isolate, '_run', execute)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    pool = manager.pool(size=1, reuse=reuse)
    acknowledged = Event()
    task_done = pool.queue.task_done

    def acknowledge():
        task_done()
        acknowledged.set()

    monkeypatch.setattr(pool.queue, 'task_done', acknowledge)
    try:
        first = pool.run([first_command, second_command])
        assert acknowledged.wait(10)
        assert first.done.is_set()
        assert first.exception is failure
        if failure is None:
            assert len(first.results) == 2
            negative, positive = first.results
            assert negative is returned[first_command]
            assert negative.success is False
            assert negative.returncode == 7
            assert negative.stdout == 'output\n'
            assert negative.stderr == 'diagnostic\n'
            assert positive is returned[second_command]
            assert positive.success
        else:
            assert first.results == []
        next_future = pool.run(next_command)
    finally:
        pool.kill()

    assert next_future.done.is_set()
    assert next_future.exception is None
    assert next_future.results == [returned[next_command]]
    assert next_future.results[0].stdout == 'next\n'
    assert len(acquired) == (1 if reuse else 2)
    commands = [first_command, second_command] if failure is None else [first_command]
    assert attempts == [*((acquired[0], command) for command in commands), (acquired[-1], next_command)]
    for isolate in acquired:
        assert not isolate.path.exists()
        assert closed.count(isolate) == 1


@pytest.mark.parametrize(
    ('operation', 'under_lock'),
    [('read-flag', True), ('validate-series', False), ('classify-series', True), ('copy-series', True), ('construct-future', True)],
)
def test_pool_run_locks_admission_operations(monkeypatch, tmp_path, operation, under_lock):
    """Validate the input before locking and hold the admission lock through submission."""
    trace = LockTraceWrapper(pool_module.Lock())
    monkeypatch.setattr(pool_module, 'Lock', lambda: trace)
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True)
    caller = current_thread()
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])

    class ObservedSeries(list):
        def __bool__(self):
            trace.notify('validate-series')
            return len(self) != 0

        def __iter__(self):
            trace.notify('copy-series')
            return super().__iter__()

    series = ObservedSeries([command])

    def read_flag(instance):
        if current_thread() is caller:
            trace.notify('read-flag')
        return vars(instance)['killed']

    def classify(value, expected_type):
        if value is series and expected_type is list:
            trace.notify('classify-series')
        return isinstance(value, expected_type)

    def create_future(commands, results):
        trace.notify('construct-future')
        assert results == []
        return Future(commands, results)

    try:
        with monkeypatch.context() as observe:
            observe.setattr(type(pool), 'killed', property(read_flag), raising=False)
            observe.setattr(pool_module, 'isinstance', classify, raising=False)
            observe.setattr(pool_module, 'Future', create_future)
            future = pool.run(series)
    finally:
        pool.kill()

    assert trace.was_event_locked(operation) is under_lock
    assert future.series == [command]
    assert future.series is not series
    assert future.done.is_set()
    assert future.exception is None
    assert len(future.results) == 1
    assert future.results[0].success


@pytest.mark.parametrize('operation', ['construct-rejection', 'raise-rejection'])
@pytest.mark.parametrize(
    'rejection',
    [
        pytest.param(('run-closed', IsolatePoolKilledError, 'Cannot submit commands after isolate pool shutdown has started.'), id='run-closed'),
        pytest.param(('kill-again', CannotKillAgainError, 'Shutdown has already been requested for this isolate pool.'), id='kill-again'),
    ],
)
def test_pool_rejects_operation_under_lock(monkeypatch, tmp_path, rejection, operation):
    """Construct and raise admission and shutdown errors before releasing the pool lock."""
    case, error_type, message = rejection

    class RejectionTrace(LockTraceWrapper):
        def __exit__(self, exc_type, exc_value, traceback):
            if exc_type is error_type:
                self.notify('raise-rejection')
            return super().__exit__(exc_type, exc_value, traceback)

    trace = RejectionTrace(pool_module.Lock())
    monkeypatch.setattr(pool_module, 'Lock', lambda: trace)
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True)
    pool.kill()
    reject = pool.kill if case == 'kill-again' else partial(pool.run, 'command')

    def create_error(*args):
        trace.notify('construct-rejection')
        return error_type(*args)

    with monkeypatch.context() as observe:
        observe.setattr(pool_module, error_type.__name__, create_error, raising=False)
        with pytest.raises(error_type, match=match(message)):
            reject()

    assert trace.was_event_locked(operation)


@pytest.mark.parametrize('operation', ['read-flag', 'check-empty'])
def test_pool_worker_checks_shutdown_under_lock(monkeypatch, tmp_path, operation):
    """After Empty, have the real worker read the flag and inspect the queue under one lock."""
    trace = LockTraceWrapper(pool_module.Lock())
    monkeypatch.setattr(pool_module, 'Lock', lambda: trace)
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True)
    caller = current_thread()
    empty = pool.queue.empty

    def read_flag(instance):
        if current_thread() is not caller:
            trace.notify('read-flag')
        return vars(instance)['killed']

    def publish_flag(instance, killed):
        vars(instance)['killed'] = killed

    def check_empty():
        if current_thread() is not caller:
            trace.notify('check-empty')
        return empty()

    monkeypatch.setattr(type(pool), 'killed', property(read_flag, publish_flag), raising=False)
    monkeypatch.setattr(pool.queue, 'empty', check_empty)
    pool.kill()

    assert not pool.threads[0].is_alive()
    assert trace.was_event_locked(operation)


@pytest.mark.parametrize('operation', ['read-flag', 'publish-flag'])
def test_pool_kill_updates_shutdown_state_under_lock(monkeypatch, tmp_path, operation):
    """Read the old shutdown flag and publish the new value under the pool lock."""
    trace = LockTraceWrapper(pool_module.Lock())
    monkeypatch.setattr(pool_module, 'Lock', lambda: trace)
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True)
    caller = current_thread()
    wait = pool.worker_finished[0].wait

    def read_flag(instance):
        if current_thread() is caller:
            trace.notify('read-flag')
        return vars(instance)['killed']

    def publish_flag(instance, killed):
        trace.notify('publish-flag')
        vars(instance)['killed'] = killed

    def wait_for_worker():
        assert wait(10), 'The worker did not observe the shutdown flag.'

    monkeypatch.setattr(type(pool), 'killed', property(read_flag, publish_flag), raising=False)
    monkeypatch.setattr(pool.worker_finished[0], 'wait', wait_for_worker)
    try:
        pool.kill()
    finally:
        if pool.threads[0].is_alive():
            vars(pool)['killed'] = True
            pool.threads[0].join(timeout=10)

    assert vars(pool)['killed'] is True
    assert trace.was_event_locked(operation)


@pytest.mark.parametrize(
    ('setting', 'exc_type', 'fast'),
    [
        pytest.param(True, RuntimeError, True, id='true-runtime-error'),
        pytest.param(True, KeyboardInterrupt, True, id='true-keyboard-interrupt'),
        pytest.param(True, SystemExit, True, id='true-system-exit'),
        pytest.param(False, RuntimeError, False, id='false-runtime-error'),
        pytest.param(ValueError, ValueError, True, id='class-matches'),
        pytest.param(ValueError, UnicodeError, True, id='subclass-matches'),
        pytest.param(ValueError, RuntimeError, False, id='class-does-not-match'),
        pytest.param(BaseException, SystemExit, True, id='base-exception-matches'),
        pytest.param(Exception, KeyboardInterrupt, False, id='exception-does-not-match-control'),
    ],
)
def test_pool_context_selects_fast_shutdown(monkeypatch, tmp_path, setting, exc_type, fast):
    """Use fast shutdown only when the body exception matches the configured policy.

    The first command blocks a worker, so the second command is still queued
    when the context exits. For a fast exit the queue is drained before the
    worker is released; for a slow exit the worker is released first and must
    process the queued command. This checks the real kill behavior rather than
    substituting kill.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    original_run = LocalIsolate._run

    def execute(isolate, command, **options):
        if command == first:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = LocalManager(tmp_path, None).pool(
        size=1,
        reuse=True,
        exit_fast_if_exception=setting,
        indicate_fast_exit=False,
    )
    original_get_nowait = pool.queue.get_nowait
    if fast:
        def drain_then_release():
            try:
                return original_get_nowait()
            except Empty:
                release.set()
                raise

        monkeypatch.setattr(pool.queue, 'get_nowait', drain_then_release)

    failure = exc_type('body failed')
    expectation = pytest.raises(exc_type)
    try:
        with expectation as caught, pool:
            first_future = pool.run(first)
            assert started.wait(10)
            second_future = pool.run(second)
            if not fast:
                release.set()
            raise failure

        assert caught.value is failure
        assert first_future.done.is_set()
        assert first_future.exception is None
        assert second_future.done.is_set()
        if fast:
            assert isinstance(second_future.exception, FastExitError)
        else:
            assert second_future.exception is None
            assert [result.stdout for result in second_future.results] == ['second\n']
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_normal_exit_uses_slow_shutdown(monkeypatch, tmp_path, wins):
    """Drain queued work on a normal context exit instead of cancelling it.

    No exception leaves the body, so __exit__ takes the slow-shutdown branch and
    never reads original_exit_exception_wins; the flag must stay inert here.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    original_run = LocalIsolate._run

    def execute(isolate, command, **options):
        if command == first:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = LocalManager(tmp_path, None).pool(size=1, reuse=True, original_exit_exception_wins=wins)
    try:
        with pool:
            first_future = pool.run(first)
            assert started.wait(10)
            second_future = pool.run(second)
            release.set()

        assert first_future.done.is_set()
        assert first_future.exception is None
        assert second_future.done.is_set()
        assert second_future.exception is None
        assert [result.stdout for result in second_future.results] == ['second\n']
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('indicate', [True, False, RuntimeError, FastExitError])
@pytest.mark.parametrize('exc_type', [RuntimeError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize('wins', [True, False])
def test_pool_context_indicates_fast_exit(monkeypatch, tmp_path, wins, indicate, exc_type):  # noqa: PLR0915
    """Shape the escaping exception per indicate_fast_exit and original_exit_exception_wins.

    With original_exit_exception_wins (the default) the body exception always
    propagates and the fast-exit indicator becomes its cause; otherwise the
    indicator propagates and the body exception becomes its cause. In both modes
    indicate_fast_exit=False re-raises the body exception unchanged. A blocked
    first command keeps the second command queued so the fast exit has something
    to cancel.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    original_run = LocalIsolate._run

    def execute(isolate, command, **options):
        if command == first:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = LocalManager(tmp_path, None).pool(
        size=1,
        reuse=True,
        exit_fast_if_exception=True,
        indicate_fast_exit=indicate,
        original_exit_exception_wins=wins,
    )
    original_get_nowait = pool.queue.get_nowait

    def drain_then_release():
        try:
            return original_get_nowait()
        except Empty:
            release.set()
            raise

    monkeypatch.setattr(pool.queue, 'get_nowait', drain_then_release)
    failure = exc_type('body failed')
    fast_exit_message = 'The isolate pool exited quickly because an exception was raised inside its context; queued tasks were cancelled.'
    # wins=True keeps the body exception primary; wins=False lets the indicator lead
    # (unless indicate_fast_exit=False, which always re-raises the body exception).
    if wins or indicate is False:
        expected_type = exc_type
    else:
        expected_type = FastExitError if indicate is True else indicate
    expectation = pytest.raises(expected_type)
    try:
        with expectation as caught, pool:
            first_future = pool.run(first)
            assert started.wait(10)
            second_future = pool.run(second)
            raise failure

        assert first_future.done.is_set()
        assert first_future.exception is None
        assert second_future.done.is_set()
        assert isinstance(second_future.exception, FastExitError)
        if indicate is False:
            assert caught.value is failure
            assert caught.value.__cause__ is None
        elif wins:
            assert caught.value is failure
            cause = caught.value.__cause__
            assert isinstance(cause, FastExitError if indicate is True else indicate)
            # The original exception escaped first, so it carries no implicit context.
            assert caught.value.__context__ is None
            assert caught.value.__suppress_context__ is True
            if indicate is True:
                assert str(cause) == fast_exit_message
        else:
            # wins=False reproduces the pre-feature chain byte for byte: the
            # indicator leads and the body exception is both its cause and context.
            assert caught.value.__cause__ is failure
            assert caught.value.__context__ is failure
            assert caught.value.__suppress_context__ is True
            if indicate is True:
                assert str(caught.value) == fast_exit_message
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('wins', [True, False])
@pytest.mark.parametrize('indicate', [True, False, RuntimeError])
def test_pool_context_does_not_indicate_without_dropped_tasks(tmp_path, wins, indicate):
    """Keep the original exception when fast shutdown did not drop any task.

    The command is completed before the body raises, so kill(fast=True) sees an
    empty queue and has nothing to indicate. The original body exception must
    escape unchanged regardless of indicate_fast_exit or
    original_exit_exception_wins: with no dropped task there is no indicator and
    no cleanup failure for wins to weigh. The traceback check pins that the
    exception escapes by passthrough rather than by a re-raise — a refactor that
    re-raised it would keep identity, __cause__ and __context__ but add an
    IsolatePool.__exit__ frame, which only the traceback reveals.
    """
    pool = LocalManager(tmp_path, None).pool(
        size=1,
        reuse=True,
        exit_fast_if_exception=True,
        indicate_fast_exit=indicate,
        original_exit_exception_wins=wins,
    )
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    failure = RuntimeError('body failed')
    expectation = pytest.raises(RuntimeError)
    try:
        with expectation as caught, pool:
            pool.run(command).wait()
            raise failure

        assert caught.value is failure
        assert caught.value.__cause__ is None
        frames = []
        tb = caught.value.__traceback__
        while tb is not None:
            frames.append(tb.tb_frame.f_code.co_name)
            tb = tb.tb_next
        assert '__exit__' not in frames
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('reuse', [True, False])
def test_pool_kill_fast_returns_false_when_queue_is_empty(tmp_path, reuse):
    """Report False when nothing was queued and clean up the reused isolate.

    Both lifecycle modes are checked: reuse=True leaves a stable isolate that
    must be destroyed, while reuse=False has no stable isolate to inspect.
    """
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=reuse)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    try:
        future = pool.run(command)
        future.wait()
        path = pool.creators[0].isolate.path if reuse else None

        assert pool.kill(fast=True) is False
        assert future.done.is_set()
        assert future.exception is None
        if path is not None:
            assert not path.exists()
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        if not pool.killed:
            pool.kill()


def test_pool_fast_kill_is_terminal(tmp_path):
    """Reject new submissions and repeated shutdowns after a fast kill."""
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    try:
        pool.run(command).wait()
        assert pool.kill(fast=True) is False

        with pytest.raises(IsolatePoolKilledError):
            pool.run(command)
        with pytest.raises(CannotKillAgainError):
            pool.kill()
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('reuse', [True, False])
def test_pool_kill_fast_cancels_queued_jobs(monkeypatch, tmp_path, reuse):
    """Cancel every queued job, mark its Future and avoid executing it.

    The first worker is blocked in a command so all remaining jobs are
    guaranteed to still be in the queue. The queue is released only after the
    fast drain has reached Empty; otherwise the worker could race the killer
    and start one of the jobs we are trying to cancel. Both isolate lifecycle
    modes are checked; only reuse=True leaves a stable isolate to verify.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    marker = tmp_path / 'queued-ran'
    queued = shell_join([
        python,
        '-c',
        f'from pathlib import Path; Path({marker.as_posix()!r}).touch()',
    ])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=reuse)
    original_get_nowait = pool.queue.get_nowait

    def drain_then_release():
        try:
            return original_get_nowait()
        except Empty:
            release.set()
            raise

    monkeypatch.setattr(pool.queue, 'get_nowait', drain_then_release)
    try:
        blocking_future = pool.run(blocking)
        assert started.wait(10)
        queued_futures = [pool.run(queued) for _ in range(2)]
        path = pool.creators[0].isolate.path if reuse else None

        assert pool.kill(fast=True) is True
        assert blocking_future.done.is_set()
        assert blocking_future.exception is None
        assert all(future.done.is_set() for future in queued_futures)
        assert all(isinstance(future.exception, FastExitError) for future in queued_futures)
        assert all(
            str(future.exception) == f'The command series {queued!r} was cancelled because the isolate pool was shut down with fast=True.'
            for future in queued_futures
        )
        assert not marker.exists()
        if path is not None:
            assert not path.exists()
        pool.queue.join()
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


def test_pool_kill_fast_waits_for_running_job(monkeypatch, tmp_path):
    """Do not interrupt an already running command while shutting down fast.

    The kill call is moved to another thread so the test can observe that it
    remains blocked until the running command is released.
    """
    started, release = Event(), Event()
    python = Path(sys.executable).as_posix()
    blocking = shell_join([python, '-c', "print('blocking')"])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command == blocking:
            started.set()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True)
    try:
        future = pool.run(blocking)
        assert started.wait(10)
        path = pool.creators[0].isolate.path

        with ThreadPoolExecutor(max_workers=1) as executor:
            stopping = executor.submit(pool.kill, fast=True)
            with pytest.raises(FutureTimeoutError):
                stopping.result(timeout=0.1)
            release.set()
            assert stopping.result(timeout=10) is False

        assert future.done.is_set()
        assert future.exception is None
        assert not path.exists()
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


def test_pool_kill_fast_cancels_jobs_on_multiple_workers(monkeypatch, tmp_path):
    """Cancel queued jobs while both workers are occupied with running commands.

    A barrier guarantees that both workers have entered their first commands
    before the test queues more work. The queue drain releases the workers only
    after all queued futures have been consumed by the killer.
    """
    started = Barrier(3, timeout=10)
    release = Event()
    python = Path(sys.executable).as_posix()
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    marker = tmp_path / 'queued-ran'
    queued = shell_join([
        python,
        '-c',
        f'from pathlib import Path; Path({marker.as_posix()!r}).touch()',
    ])
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        if command in (first, second):
            started.wait()
            assert release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).pool(size=2, reuse=True)
    original_get_nowait = pool.queue.get_nowait

    def drain_then_release():
        try:
            return original_get_nowait()
        except Empty:
            release.set()
            raise

    monkeypatch.setattr(pool.queue, 'get_nowait', drain_then_release)
    try:
        blocking_futures = [pool.run(first), pool.run(second)]
        started.wait()
        queued_futures = [pool.run(queued), pool.run(queued)]
        paths = [creator.isolate.path for creator in pool.creators]

        assert pool.kill(fast=True) is True
        assert all(future.done.is_set() and future.exception is None for future in blocking_futures)
        assert all(future.done.is_set() and isinstance(future.exception, FastExitError) for future in queued_futures)
        assert all(
            str(future.exception) == f'The command series {queued!r} was cancelled because the isolate pool was shut down with fast=True.'
            for future in queued_futures
        )
        assert not marker.exists()
        assert all(not path.exists() for path in paths)
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        release.set()
        if not pool.killed:
            pool.kill()


def test_pool_kill_fast_propagates_cleanup_errors(monkeypatch, tmp_path):
    """Report an isolate cleanup failure during fast shutdown like normal shutdown."""
    pool = DirectoriesManager(tmp_path).pool(size=1, reuse=True)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    cleanup_error = OSError('cleanup failed')
    try:
        future = pool.run(command)
        future.wait()
        isolate = pool.creators[0].isolate
        close = isolate.kill

        def fail_close():
            close()
            raise cleanup_error

        monkeypatch.setattr(isolate, 'kill', fail_close)
        expected = ExceptionGroup if sys.version_info >= (3, 11) else OSError
        with pytest.raises(expected) as caught:
            pool.kill(fast=True)

        if sys.version_info >= (3, 11):
            assert caught.value.exceptions == (cleanup_error,)
        else:
            assert caught.value is cleanup_error
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('exception', [True, False])
def test_run_many_propagates_cancelled_future(monkeypatch, tmp_path, exception):  # noqa: PLR0915
    """Let run_many expose a cancelled pending Future through its exception policy.

    One worker is kept blocked by a separate task so the run_many window has a
    second worker for the first and second jobs. The second job then blocks that
    worker, while the third job stays queued. Fast shutdown cancels the third
    job; the test checks both the default propagation and exception=False.
    """
    blocker_started, blocker_release = Event(), Event()
    second_started, second_release = Event(), Event()
    third_queued = Event()
    python = Path(sys.executable).as_posix()
    blocker = shell_join([python, '-c', "print('blocker')"])
    first = shell_join([python, '-c', "print('first')"])
    second = shell_join([python, '-c', "print('second')"])
    third = shell_join([python, '-c', "print('third')"])
    original_run = LocalIsolate._run

    def execute(isolate, command, **options):
        if command == blocker:
            blocker_started.set()
            assert blocker_release.wait(10)
        if command == second:
            second_started.set()
            assert second_release.wait(10)
        return original_run(isolate, command, **options)

    monkeypatch.setattr(LocalIsolate, '_run', execute)
    pool = LocalManager(tmp_path, None).pool(size=2, reuse=True)
    original_put = pool.queue.put

    def put_with_signal(future):
        original_put(future)
        if future.series == third:
            third_queued.set()

    monkeypatch.setattr(pool.queue, 'put', put_with_signal)
    original_get_nowait = pool.queue.get_nowait

    def drain_then_release():
        try:
            return original_get_nowait()
        except Empty:
            second_release.set()
            blocker_release.set()
            raise

    monkeypatch.setattr(pool.queue, 'get_nowait', drain_then_release)
    try:
        blocker_future = pool.run(blocker)
        assert blocker_started.wait(10)
        batches = pool.run_many([first, second, third], exception=exception)
        assert [result.stdout for result in next(batches)] == ['first\n']
        assert second_started.wait(10)

        with ThreadPoolExecutor(max_workers=1) as executor:
            next_batch = executor.submit(next, batches)
            assert third_queued.wait(10)
            assert pool.kill(fast=True) is True
            assert [result.stdout for result in next_batch.result(timeout=10)] == ['second\n']

        if exception is True:
            with pytest.raises(FastExitError):
                next(batches)
        else:
            assert next(batches) == []

        assert blocker_future.done.is_set()
        assert blocker_future.exception is None
        assert all(not thread.is_alive() for thread in pool.threads)
    finally:
        second_release.set()
        blocker_release.set()
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('plugin', ['local', 'directories'])
@pytest.mark.parametrize('reuse', [False, True])
def test_pool_runners_declare_the_manager_python_in_both_modes(tmp_path, plugin, reuse):
    """Report the manager's declaration through the runner the pool hands out.

    The runner protocol gained get_python(), and a pool worker receives its
    runner from LazyCommandRunnerCreator: a stable isolate when reusing, a
    fresh proxy otherwise. This pins that both runner kinds answer the creating
    manager's declaration, so a pool never reports a different Python than the
    manager itself. The runner is taken before any task is submitted — the
    workers idle on the empty queue, so there is no race — and the pool is
    killed afterwards to release the stable isolate.
    """
    manager = LocalManager(tmp_path, None) if plugin == 'local' else DirectoriesManager(tmp_path)
    pool = manager.pool(size=1, reuse=reuse)
    try:
        creator = pool.creators[0]
        runner = creator.get_runner()
        assert runner.get_python() == manager.get_python() == sys.executable
        assert runner.manager is manager
        if reuse:
            assert runner is creator.isolate
        else:
            assert isinstance(runner, ProxyManagerWithState)
            assert creator.get_runner() is not runner
    finally:
        if not pool.killed:
            pool.kill()


@pytest.mark.parametrize('reuse', [False, True])
def test_pool_runners_report_none_for_manager_without_declaration(tmp_path, reuse):
    """Propagate a missing declaration as None through both runner kinds.

    Both builtin managers override get_python(), so the base None is only
    observable through a manager that stays silent. This pins that neither the
    isolate runner (reuse=True) nor the proxy runner (reuse=False) invents a
    placeholder path — a value that would be used to launch an interpreter.
    """
    class SilentManager(AbstractManager):
        def __init__(self, path, exclude=None, prepare=None, packages=None):
            super().__init__(path, exclude, prepare, packages)
            self.lock = Lock()

        def _get(self, state, token=DefaultToken()):  # noqa: B008, ARG002
            return LocalIsolate(self.lock, self.path, manager=self)

        def read(self):
            return b''

    manager = SilentManager(tmp_path, None)
    assert manager.get_python() is None
    pool = manager.pool(size=1, reuse=reuse)
    try:
        runner = pool.creators[0].get_runner()
        assert runner.get_python() is None
        assert runner.manager is manager
    finally:
        if not pool.killed:
            pool.kill()


def test_pool_runs_runner_without_python_declaration(tmp_path):
    """Keep serving tasks to a runner that predates the get_python protocol member.

    The runner protocol gained get_python(), but the pool must not require it:
    a third-party runner written before the change physically lacks the method,
    and serving it must still work. This pins that pool execution never calls
    get_python() on the runner, so an old runner is not broken by the new
    protocol member.
    """
    class LegacyRunner:
        def __init__(self, state):
            self.state = state

        def run(self, command):
            return SimpleRunResult(command != 'fail')

        def chain(self, *commands):
            return [SimpleRunResult(command != 'fail') for command in commands]

        def kill(self):
            pass

    class LegacyManager(AbstractManager):
        def _get(self, state, token=DefaultToken()):  # noqa: B008, ARG002
            return LegacyRunner(state)

        def read(self):
            return b''

    manager = LegacyManager(tmp_path, None)
    pool = manager.pool(size=1, reuse=True)
    try:
        assert [result.success for result in pool.run('anything').wait()] == [True]
        assert [result.success for batch in pool.run_many(['one', 'two']) for result in batch] == [True, True]
    finally:
        if not pool.killed:
            pool.kill()


def test_pool_runner_python_stable_across_infrastructure_retries(tmp_path, monkeypatch):
    """Keep reporting the declaration after a failed runner is replaced.

    When a runner fails with InfrastructureError the pool resets its creator
    and asks for a fresh runner. This pins that the replacement still reports
    the manager's declaration and that the destroyed original keeps answering
    it — recreation must not lose the declaration. Only reuse=True is covered:
    there the recreation destroys a stable isolate and builds a new one, which
    is the meaningful case; reuse=False hands out a fresh proxy per call and is
    already covered by the both-modes test.
    """
    manager = DirectoriesManager(tmp_path, None)
    created = []
    original_get = manager._get

    def tracking_get(state, token=None):
        isolate = original_get(state, token=token)
        created.append(isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', tracking_get)

    run_calls = []

    def flaky_run(self, command, token=None):  # noqa: ARG001
        run_calls.append(command)
        if len(run_calls) == 1:
            raise InfrastructureError('first attempt fails')
        return SimpleRunResult(True)

    monkeypatch.setattr(DirectoriesIsolate, '_run', flaky_run)

    pool = manager.pool(size=1, reuse=True, infrastructure_retries=1)
    try:
        future = pool.run(shell_join([Path(sys.executable).as_posix(), '-c', 'pass']))
        assert [result.success for result in future.wait()] == [True]
        assert len(created) == 2
        assert created[0].used is True
        assert created[0].get_python() == sys.executable
        assert created[1] is pool.creators[0].isolate
        assert created[1].get_python() == sys.executable
    finally:
        if not pool.killed:
            pool.kill()
