import sys
from functools import partial
from pathlib import Path
from shlex import join as shell_join
from threading import current_thread

import pytest
from full_match import match
from locklib import LockTraceWrapper

from throng.abstracts.pool import pool as pool_module
from throng.abstracts.pool.future import Future
from throng.errors import CannotKillAgainError, IsolatePoolKilledError
from throng.extensions.local.manager import LocalManager


@pytest.mark.parametrize('operation', ['read-flag', 'validate-series', 'classify-series', 'copy-series', 'construct-future'])
def test_pool_run_performs_submission_operation_under_lock(monkeypatch, tmp_path, operation):
    """Read state, inspect and copy the commands, and build the future under the admission lock."""
    trace = LockTraceWrapper(pool_module.Lock())
    monkeypatch.setattr(pool_module, 'Lock', lambda: trace)
    pool = LocalManager(tmp_path, None).get_pool(size=1, reuse=True)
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

    assert trace.was_event_locked(operation)
    assert future.series == [command]
    assert future.series is not series
    assert future.done
    assert future.exception is None
    assert len(future.results) == 1
    assert future.results[0].success


@pytest.mark.parametrize('operation', ['construct-rejection', 'raise-rejection'])
@pytest.mark.parametrize(
    'rejection',
    [
        pytest.param(('run-closed', IsolatePoolKilledError, 'Cannot submit commands after isolate pool shutdown has started.'), id='run-closed'),
        pytest.param(('run-empty', ValueError, 'Expected a non-empty command string or a non-empty list of commands.'), id='run-empty'),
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
    pool = LocalManager(tmp_path, None).get_pool(size=1, reuse=True)
    if case != 'run-empty':
        pool.kill()
    reject = pool.kill if case == 'kill-again' else partial(pool.run, [])

    def create_error(*args):
        trace.notify('construct-rejection')
        return error_type(*args)

    try:
        with monkeypatch.context() as observe:
            observe.setattr(pool_module, error_type.__name__, create_error, raising=False)
            with pytest.raises(error_type, match=match(message)):
                reject()
    finally:
        if case == 'run-empty':
            pool.kill()

    assert trace.was_event_locked(operation)


@pytest.mark.parametrize('operation', ['read-flag', 'check-empty'])
def test_pool_worker_checks_shutdown_under_lock(monkeypatch, tmp_path, operation):
    """After Empty, have the real worker read the flag and inspect the queue under one lock."""
    trace = LockTraceWrapper(pool_module.Lock())
    monkeypatch.setattr(pool_module, 'Lock', lambda: trace)
    pool = LocalManager(tmp_path, None).get_pool(size=1, reuse=True)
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
    pool = LocalManager(tmp_path, None).get_pool(size=1, reuse=True)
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
