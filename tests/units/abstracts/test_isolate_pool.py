import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty
from shlex import join as shell_join
from threading import Event, current_thread

import pytest
from locklib import LockTraceWrapper

from throng.errors import InfrastructureError
from throng.extensions.directories.isolate import DirectoriesIsolate
from throng.extensions.directories.manager import DirectoriesManager
from throng.extensions.local.isolate import LocalIsolate
from throng.extensions.local.manager import LocalManager


@pytest.mark.parametrize(('reuse', 'isolate_count'), [(True, 2), (False, 4)])
def test_pool_runs_parallel_jobs_with_expected_reuse(monkeypatch, tmp_path, reuse, isolate_count):  # noqa: PLR0915
    """Run two waves on real directories and observe per-worker reuse and cleanup.

    Events gate the jobs at the subprocess boundary. The package command records
    an installation marker locally so the real install path needs no package index.
    """
    python = Path(sys.executable).as_posix()
    prepare = shell_join([python, '-c', "with open('setup', 'a') as log: log.write('prepared\\n')"])
    install = shell_join([python, '-c', "with open('setup', 'a') as log: log.write('installed\\n')"])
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
    pool = manager.get_pool(size=2, reuse=reuse)
    try:
        futures = [pool.run(command) for command in commands]
        assert started['first'].wait(10)
        assert started['second'].wait(10)
        assert not started['third'].is_set()
        assert not started['fourth'].is_set()
        assert all(not future.done for future in futures)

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
        assert future.done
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
    pool = manager.get_pool(size=1, reuse=reuse, state=state, infrastructure_retries=1)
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
        assert future.done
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
    pool = manager.get_pool(size=1, reuse=True)
    try:
        first = pool.run(blocking)
        assert started.wait(10)
        queued = pool.run(commands)
        commands[:] = [shell_join([python, '-c', "print('changed')"])]

        assert queued.series == original_commands
        assert not queued.done
        assert queued.exception is None
        assert queued.results == []
        assert first.results is not queued.results
        assert actual_commands == [blocking]
    finally:
        release.set()
        pool.kill()

    assert actual_commands == [blocking, *original_commands]
    assert first.done
    assert first.exception is None
    assert first.results[0] is completed[0]
    assert queued.done
    assert queued.exception is None
    assert [result.stdout for result in queued.results] == ['A\n', 'B\n']
    assert all(actual is expected for actual, expected in zip(queued.results, completed[1:]))


@pytest.mark.parametrize('shutdown', [False, True], ids=['open', 'shutdown-after-submit'])
def test_pool_rechecks_queue_after_empty(monkeypatch, tmp_path, shutdown):
    """Run a real command after a delayed Empty, including while shutdown drains the queue."""
    command = shell_join([
        Path(sys.executable).as_posix(), '-c',
        "from pathlib import Path; p = Path('executions'); p.write_text((p.read_text() if p.exists() else '') + 'run\\n'); print('completed')",
    ])
    manager = LocalManager(tmp_path, None)
    pool = manager.get_pool(size=1, reuse=True)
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

    assert future.done
    assert future.exception is None
    assert [result.stdout for result in future.results] == ['completed\n']
    assert (tmp_path / 'executions').read_text() == 'run\n'
    assert not pool.threads[0].is_alive()


def test_pool_accepts_job_atomically_with_shutdown(monkeypatch, tmp_path):
    """Enqueue the returned future under the admission lock before shutdown drains it."""
    command = shell_join([
        Path(sys.executable).as_posix(), '-c',
        "from pathlib import Path; p = Path('executions'); p.write_text((p.read_text() if p.exists() else '') + 'run\\n'); print('completed')",
    ])
    manager = LocalManager(tmp_path, None)
    pool = manager.get_pool(size=1, reuse=True)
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
    assert future.done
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
    pool = manager.get_pool(size=1, reuse=reuse, state=snapshot, infrastructure_retries=1)
    try:
        future = pool.run(commands[0] if isinstance(series, str) else commands)
        if not recovers:
            following = pool.run(next_command)
    finally:
        pool.kill()

    assert future.done
    assert executions[0] == commands[:2]
    assert executions[1] == (commands if recovers else commands[:2])
    if recovers:
        assert future.exception is None
        assert [result.stdout for result in future.results] == [f'{label}\n' for label in labels]
        assert all(actual is expected for actual, expected in zip(future.results, results[1]))
    else:
        assert future.exception is last_error
        assert future.results == []
        assert following.done
        assert following.exception is None
        assert [result.stdout for result in following.results] == ['next task\n']
        assert following.results[0] is results[3][0]
    assert [state for _, state in acquisitions] == [snapshot] * (2 if recovers else 4)
    assert lifecycle == [(operation, isolate) for isolate, _ in acquisitions for operation in ('open', 'close')]
    assert all(not isolate.path.exists() for isolate, _ in acquisitions)


@pytest.mark.parametrize('reuse', [True, False])
@pytest.mark.parametrize('error_type', [None, OSError, KeyboardInterrupt, SystemExit])
def test_pool_publishes_task_outcome(monkeypatch, tmp_path, reuse, error_type):  # noqa: PLR0915
    """Publish real exit results or the original raised error and keep the worker available."""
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
    pool = manager.get_pool(size=1, reuse=reuse)
    acknowledged = Event()
    task_done = pool.queue.task_done

    def acknowledge():
        task_done()
        acknowledged.set()

    monkeypatch.setattr(pool.queue, 'task_done', acknowledge)
    try:
        first = pool.run([first_command, second_command])
        assert acknowledged.wait(10)
        assert first.done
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

    assert next_future.done
    assert next_future.exception is None
    assert next_future.results == [returned[next_command]]
    assert next_future.results[0].stdout == 'next\n'
    assert len(acquired) == (1 if reuse else 2)
    commands = [first_command, second_command] if failure is None else [first_command]
    assert attempts == [*((acquired[0], command) for command in commands), (acquired[-1], next_command)]
    for isolate in acquired:
        assert not isolate.path.exists()
        assert closed.count(isolate) == 1
