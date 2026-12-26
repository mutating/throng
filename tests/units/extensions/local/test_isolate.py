import inspect
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from unittest.mock import MagicMock, Mock, call

import pytest
from cantok import DefaultToken, SimpleToken
from full_match import match

from throng.abstracts.meta import Benchmarks, IsolateMeta, Resources
from throng.abstracts.results import SimpleRunResult
from throng.errors import CannotInstallDependencyError, InterruptedInstallationError
from throng.extensions.local.isolate import LocalIsolate


@pytest.mark.parametrize('path_kind', ['default', 'existing', 'missing'])
def test_constructor_preserves_resources(tmp_path, path_kind):
    """Store the supplied lock, path and manager without creating or validating directories."""
    lock = Lock()
    options = {
        'default': {},
        'existing': {'path': tmp_path},
        'missing': {'path': tmp_path / 'missing'},
    }

    provider = Mock()
    isolate = LocalIsolate(lock, manager=provider, **options[path_kind])

    assert isolate.lock is lock
    assert isolate.path == options[path_kind].get('path', Path())
    assert isolate.manager is provider
    assert list(tmp_path.iterdir()) == []


def test_meta_reports_shared_resources_without_measurements(tmp_path):
    """Expose shared local resources even when benchmark results are unavailable."""
    isolate = LocalIsolate(Lock(), tmp_path, manager=Mock())

    assert isolate.meta == IsolateMeta(
        id=isolate.get_id(),
        resources=Resources(
            benchmarks=Benchmarks(None, None),
            shared=True,
            shared_with=None,
            internet=True,
        ),
    )


@pytest.mark.parametrize(
    'command',
    ['', ' ', 'command', 'Привет', 'one\ntwo', '"a b"; x'],
)
@pytest.mark.parametrize('token_kind', ['default', 'active', 'cancelled'])
def test_run_forwards_command_and_token(tmp_path, monkeypatch, command, token_kind):
    """Forward commands with the source directory, capture options and cancellation."""
    isolate = LocalIsolate(Lock(), tmp_path, manager=Mock())
    run = Mock(return_value=SimpleRunResult(True))
    monkeypatch.setattr('throng.extensions.local.isolate.run', run)
    token = SimpleToken(cancelled=token_kind == 'cancelled')

    result = isolate.run(
        command,
        **({} if token_kind == 'default' else {'token': token}),
    )

    passed_token = run.call_args.kwargs['token']
    if token_kind == 'default':
        assert isinstance(passed_token, DefaultToken)
    else:
        assert passed_token is token
    run.assert_called_once_with(
        command,
        token=passed_token,
        catch_output=True,
        catch_exceptions=True,
        directory=tmp_path,
    )
    assert result is run.return_value


@pytest.mark.parametrize(
    'outcome',
    [
        (True, 0, '\n世界\n', ' warning\n', False),
        (False, 1, '', 'error', False),
        (False, None, None, None, False),
        (False, -9, 'partial', '', True),
        (False, 0, '', '', True),
        (True, 1, 'output', 'diagnostic', False),
    ],
)
def test_run_preserves_result_and_holds_lock(tmp_path, monkeypatch, outcome):
    """Protect execution and preserve result fields without changing isolate identity."""
    lock = Lock()
    isolate = LocalIsolate(lock, tmp_path, manager=Mock())
    original_id = isolate.get_id()
    success, code, stdout, stderr, killed = outcome
    fields = {
        'success': success,
        'returncode': code,
        'stdout': stdout,
        'stderr': stderr,
        'killed_by_token': killed,
    }
    expected = Mock(**fields)

    def execute(*_args, **_kwargs):
        assert lock.locked()
        return expected

    monkeypatch.setattr('throng.extensions.local.isolate.run', execute)

    assert isolate.run('command') is expected
    assert isolate.get_id() == isolate.meta.id == original_id
    assert {name: getattr(expected, name) for name in fields} == fields
    assert not lock.locked()


@pytest.mark.parametrize('error_type', [RuntimeError, OSError, KeyboardInterrupt])
def test_execution_error_releases_lock(tmp_path, monkeypatch, error_type):
    """Preserve executor errors, release the lock and keep the same ID through a retry."""
    lock = Lock()
    isolate = LocalIsolate(lock, tmp_path, manager=Mock())
    original_id = isolate.get_id()
    error = error_type('execution failed')
    expected = SimpleRunResult(True)
    run = Mock(side_effect=[error, expected])
    monkeypatch.setattr('throng.extensions.local.isolate.run', run)

    with pytest.raises(error_type) as caught:
        isolate.run('failing')

    assert caught.value is error
    assert isolate.get_id() == isolate.meta.id == original_id
    assert not lock.locked()
    assert isolate.run('retry') is expected
    assert isolate.get_id() == isolate.meta.id == original_id
    assert not lock.locked()


@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt])
def test_lock_failure_prevents_execution(tmp_path, monkeypatch, error_type):
    """Do not reach the executor if entering the command lock fails."""
    lock = MagicMock()
    error = error_type('lock failed')
    lock.__enter__.side_effect = error
    isolate = LocalIsolate(lock, tmp_path, manager=Mock())
    run = Mock()
    monkeypatch.setattr('throng.extensions.local.isolate.run', run)

    with pytest.raises(error_type) as caught:
        isolate.run('command')

    assert caught.value is error
    run.assert_not_called()
    lock.__exit__.assert_not_called()


@pytest.mark.parametrize('populated', [False, True])
def test_read_returns_empty_state_without_changes(tmp_path, monkeypatch, populated):
    """Return empty state without reading files, changing their contents or replacing the ID."""
    isolate = LocalIsolate(Lock(), tmp_path, manager=Mock())
    original_id = isolate.get_id()

    for content in (b'original', b'changed'):
        if populated:
            (tmp_path / 'file').write_bytes(content)
        operations = {
            name: Mock(
                side_effect=AssertionError(f'Local state must not read files: {name}'),
            )
            for name in ('builtins.open', 'io.open', 'os.scandir', 'os.listdir')
        }
        with monkeypatch.context() as patcher:
            for name, operation in operations.items():
                patcher.setattr(name, operation)
            assert isolate.read() == b''
            assert isolate.get_id() == isolate.meta.id == original_id
        for operation in operations.values():
            operation.assert_not_called()
        if populated:
            assert (tmp_path / 'file').read_bytes() == content
    assert list(tmp_path.iterdir()) == ([tmp_path / 'file'] if populated else [])


@pytest.mark.parametrize('repetitions', [1, 3])
@pytest.mark.parametrize('populated', [False, True])
def test_kill_preserves_source_files(tmp_path, repetitions, populated):
    """Leave the original local directory intact when releasing an isolate."""
    if populated:
        (tmp_path / 'nested').mkdir()
        (tmp_path / 'nested' / 'file').write_bytes(b'keep')
    isolate = LocalIsolate(Lock(), tmp_path, manager=Mock())

    for _ in range(repetitions):
        assert isolate.kill() is None

    assert tmp_path.is_dir()
    if populated:
        assert (tmp_path / 'nested' / 'file').read_bytes() == b'keep'
    else:
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    'packages',
    [(), ('package',), ('one', 'two', 'one'), ('pkg==1.2', 'pkg[extra]')],
)
@pytest.mark.parametrize(
    ('returncode', 'stderr'),
    [(None, None), (0, ''), (0, 'installer warning'), (1, ''), (-9, '')],
)
def test_install_preserves_package_order(
    tmp_path,
    monkeypatch,
    packages,
    returncode,
    stderr,
):
    """Install packages in order while retaining identity, even when run is replaced by a mock."""
    isolate = LocalIsolate(Lock(), tmp_path, manager=Mock())
    original_id = isolate.get_id()
    run = Mock(return_value=SimpleRunResult(True, returncode, 'installed', stderr))
    monkeypatch.setattr(isolate, 'run', run)

    assert isolate.install(*packages) is None
    assert isolate.get_id() == isolate.meta.id == original_id
    token = run.call_args_list[0].kwargs['token'] if packages else None
    if packages:
        assert isinstance(token, DefaultToken)
        assert all(entry.kwargs['token'] is token for entry in run.call_args_list)
    assert run.call_args_list == [
        call(f'pip install {package}', token=token) for package in packages
    ]


@pytest.mark.parametrize('position', [0, 1, 2])
@pytest.mark.parametrize('returncode', [0, 1, None])
def test_install_stops_at_unsuccessful_result(
    tmp_path,
    monkeypatch,
    position,
    returncode,
):
    """Stop at the first failed package and retain the live isolate ID after installation raises."""
    isolate = LocalIsolate(Lock(), tmp_path, manager=Mock())
    original_id = isolate.get_id()
    packages = ('one', 'two', 'three')
    run = Mock(
        side_effect=[SimpleRunResult(True)] * position
        + [SimpleRunResult(False, returncode)],
    )
    monkeypatch.setattr(isolate, 'run', run)

    with pytest.raises(CannotInstallDependencyError):
        isolate.install(*packages)

    assert isolate.get_id() == isolate.meta.id == original_id
    token = run.call_args_list[0].kwargs['token']
    assert isinstance(token, DefaultToken)
    assert all(entry.kwargs['token'] is token for entry in run.call_args_list)
    assert run.call_args_list == [
        call(f'pip install {package}', token=token) for package in packages[: position + 1]
    ]


@pytest.mark.parametrize('cancel_before_installation', [False, True])
def test_install_stops_when_token_is_cancelled(tmp_path, monkeypatch, cancel_before_installation):
    """Stop before the first or next cancelled package without replacing the live isolate ID."""
    isolate = LocalIsolate(Lock(), tmp_path, manager=Mock())
    original_id = isolate.get_id()
    token = SimpleToken(cancelled=cancel_before_installation)
    run = Mock(return_value=SimpleRunResult(True))
    if not cancel_before_installation:
        def cancel_after_first(*_args, **_kwargs):
            token.cancel()
            return SimpleRunResult(True)
        run.side_effect = cancel_after_first
    monkeypatch.setattr(isolate, 'run', run)

    skipped = 'first' if cancel_before_installation else 'second'
    with pytest.raises(InterruptedInstallationError, match=match(f'The installation of package {skipped!r} has been cancelled.')):
        isolate.install('first', 'second', token=token)

    assert isolate.get_id() == isolate.meta.id == original_id
    assert run.call_args_list == (
        [] if cancel_before_installation else [call('pip install first', token=token)]
    )
    if not cancel_before_installation:
        assert run.call_args.kwargs['token'] is token


@pytest.mark.parametrize('position', [0, 1, 2])
@pytest.mark.parametrize('error_type', [RuntimeError, OSError, KeyboardInterrupt])
def test_install_preserves_execution_exception(
    tmp_path,
    monkeypatch,
    position,
    error_type,
):
    """Preserve installer execution errors and the isolate ID without trying later packages."""
    isolate = LocalIsolate(Lock(), tmp_path, manager=Mock())
    original_id = isolate.get_id()
    error = error_type('installer failed')
    run = Mock(side_effect=[SimpleRunResult(True)] * position + [error])
    monkeypatch.setattr(isolate, 'run', run)

    with pytest.raises(error_type) as caught:
        isolate.install('one', 'two', 'three')

    assert isolate.get_id() == isolate.meta.id == original_id
    assert caught.value is error
    assert run.call_count == position + 1


def test_constructor_requires_keyword_only_manager(tmp_path):
    """Reject an isolate built without the manager keyword and refuse positional wiring.

    The manager is the isolate's only source of the Python declaration, so it
    must be mandatory and keyword-only: an isolate silently built without it
    would fail with a confusing error far from the mistake. Every existing
    test passes the keyword explicitly, so the signature itself is pinned —
    an optional-with-default mutation would survive them all.
    """
    parameter = inspect.signature(LocalIsolate.__init__).parameters['manager']
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty

    with pytest.raises(TypeError, match='missing 1 required keyword-only argument'):
        LocalIsolate(Lock())

    with pytest.raises(TypeError, match='positional arguments but 4 were given'):
        LocalIsolate(Lock(), tmp_path, Mock())


def test_destroyed_isolate_still_reports_declaration(tmp_path, monkeypatch):
    """Keep answering get_python() after kill() without touching the lock.

    The declaration is manager metadata, not isolate resource: releasing the
    isolate must not silence it, and answering must not take the lock. The
    local kill() is a no-op, so this mirrors the directories variant where
    destroying the directory must not silence the declaration either.
    """
    manager = Mock()
    manager.get_python.return_value = '/manager/python'
    isolate = LocalIsolate(Lock(), tmp_path, manager=manager)
    observed_lock = MagicMock()
    monkeypatch.setattr(isolate, 'lock', observed_lock)

    isolate.kill()
    observed_lock.reset_mock()

    assert isolate.get_python() == '/manager/python'
    assert isolate.get_python() == '/manager/python'
    assert observed_lock.mock_calls == []


def test_get_python_answers_while_a_command_holds_the_shared_lock(tmp_path, monkeypatch):
    """Keep answering get_python() while another isolate's command holds the shared lock.

    LocalManager hands the same lock to every isolate and the manager itself,
    so a delegation that took the lock would block behind unrelated long
    commands. The query runs in a worker thread joined with a timeout: a
    locking mutant must fail the test, not hang the suite.
    """
    manager = Mock()
    manager.get_python.return_value = '/manager/python'
    lock = Lock()
    entered = Event()
    release = Event()

    def hold(*_args, **_kwargs):
        entered.set()
        release.wait(10)
        return SimpleRunResult(True)

    monkeypatch.setattr('throng.extensions.local.isolate.run', Mock(side_effect=hold))
    first = LocalIsolate(lock, tmp_path, manager=manager)
    second = LocalIsolate(lock, tmp_path, manager=manager)

    with ThreadPoolExecutor(max_workers=2) as pool:
        command = pool.submit(first.run, 'command')
        assert entered.wait(10)
        answer = []
        query = pool.submit(lambda: answer.append(second.get_python()))
        query.result(timeout=5)
        release.set()
        command.result(timeout=5)

    assert answer == ['/manager/python']


def test_get_python_does_not_read_state_or_spawn(tmp_path, monkeypatch):
    """Answer get_python() without reading files, running commands or asking the manager for state.

    The declaration is manager metadata; deriving it from the isolate's
    directory or from the manager's state would make a cheap question touch
    real resources. Every channel is blocked with an AssertionError so any
    reach for it fails the test instead of silently answering.
    """
    manager = Mock()
    manager.get_python.return_value = '/manager/python'
    monkeypatch.setattr(manager, 'read', Mock(side_effect=AssertionError('manager.read must not be called')))
    monkeypatch.setattr(manager, '_get', Mock(side_effect=AssertionError('manager._get must not be called')))
    isolate = LocalIsolate(Lock(), tmp_path, manager=manager)
    operations = {
        name: Mock(side_effect=AssertionError(f'Unexpected access: {name}'))
        for name in (
            'builtins.open',
            'io.open',
            'os.scandir',
            'os.listdir',
            'throng.extensions.local.isolate.run',
        )
    }
    with monkeypatch.context() as patcher:
        for name, spy in operations.items():
            patcher.setattr(name, spy)
        assert isolate.get_python() == '/manager/python'
    for spy in operations.values():
        spy.assert_not_called()
