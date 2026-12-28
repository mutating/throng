import inspect
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import DEFAULT, MagicMock, Mock, call

import pytest
from cantok import DefaultToken, SimpleToken
from full_match import match

from throng.abstracts.meta import Benchmarks, IsolateMeta, Resources
from throng.abstracts.results import SimpleRunResult
from throng.errors import CannotInstallDependencyError, InterruptedInstallationError
from throng.extensions.directories.errors import DirectoryDoesNotExistError
from throng.extensions.directories.isolate import DirectoriesIsolate
from throng.extensions.directories.read import read_directory


@pytest.mark.parametrize(
    'files',
    [(), (('file', b''),), (('nested/файл', b'\x00\xff'), ('with spaces', b'text'))],
)
@pytest.mark.parametrize('exclude', [None, [], ['cache/', '*.tmp', '!keep.tmp']])
def test_constructor_restores_snapshot(files, exclude):
    """Create a live temporary directory containing exactly the supplied files, storing the manager as given."""
    expected_exclude = None if exclude is None else exclude.copy()
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as archive:
        for name, data in files:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, BytesIO(data))

    provider = Mock()
    isolate = DirectoriesIsolate(buffer.getvalue(), exclude, manager=provider)
    try:
        assert isinstance(isolate.path, Path)
        assert isolate.path == Path(isolate.directory.name)
        assert isolate.path.is_dir()
        assert isolate.used is False
        assert not isolate.lock.locked()
        assert isolate.exclude == expected_exclude
        assert isolate.manager is provider
        assert {
            path.relative_to(isolate.path).as_posix(): path.read_bytes()
            for path in isolate.path.rglob('*')
            if path.is_file()
        } == dict(files)
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


def test_meta_reports_shared_resources_without_measurements():
    """Report shared host resources despite restoring files into a separate directory."""
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode='w'):
        pass
    isolate = DirectoriesIsolate(buffer.getvalue(), None, manager=Mock())
    try:
        assert isolate.meta == IsolateMeta(
            id=isolate.get_id(),
            resources=Resources(
                benchmarks=Benchmarks(None, None),
                shared=True,
                shared_with=None,
                internet=True,
            ),
        )
    finally:
        isolate.kill()


@pytest.mark.parametrize(
    ('mode', 'module'),
    [('w', None), ('w:gz', 'gzip'), ('w:bz2', 'bz2'), ('w:xz', 'lzma')],
)
def test_constructor_accepts_supported_tar_formats(mode, module):
    """Autodetect supported TAR compression when restoring a state."""
    if module:
        pytest.importorskip(module)
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:
        member = tarfile.TarInfo('file')
        member.size = 4
        archive.addfile(member, BytesIO(b'data'))

    isolate = DirectoriesIsolate(buffer.getvalue(), None, manager=Mock())
    try:
        assert (isolate.path / 'file').read_bytes() == b'data'
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize(
    'failure',
    [b'', b'not an archive', OSError('restore failed'), KeyboardInterrupt(), SystemExit(2)],
)
def test_constructor_cleans_directory_if_snapshot_is_invalid(monkeypatch, failure):
    """Remove the allocated directory before exposing a snapshot restoration error."""
    allocated = []

    def allocate():
        directory = TemporaryDirectory()
        allocated.append(Path(directory.name))
        return directory

    monkeypatch.setattr('throng.extensions.directories.isolate.TemporaryDirectory', allocate)
    if isinstance(failure, BaseException):
        monkeypatch.setattr(DirectoriesIsolate, 'set_state', Mock(side_effect=failure))
    expected_error = type(failure) if isinstance(failure, BaseException) else tarfile.ReadError
    try:
        with pytest.raises(expected_error) as caught:
            DirectoriesIsolate(failure if isinstance(failure, bytes) else b'state', None, manager=Mock())
        if isinstance(failure, BaseException):
            assert caught.value is failure
        assert caught.value.__traceback__ is not None
        assert len(allocated) == 1
        assert not allocated[0].exists()
    finally:
        for path in allocated:
            if path.exists():
                rmtree(path)


@pytest.mark.parametrize('change', ['add', 'replace', 'nested'])
def test_set_state_updates_live_files(tmp_path, change):
    """Apply a new snapshot to the live directory without replacing its ID or changing the source."""
    (tmp_path / 'file').write_bytes(b'original')
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    original_id = isolate.get_id()
    name = {'add': 'new', 'replace': 'file', 'nested': 'nested/new'}[change]
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as archive:
        member = tarfile.TarInfo(name)
        member.size = 7
        archive.addfile(member, BytesIO(b'changed'))
    try:
        assert isolate.set_state(buffer.getvalue()) is None
        assert isolate.get_id() == isolate.meta.id == original_id
        assert (isolate.path / name).read_bytes() == b'changed'
        assert (tmp_path / 'file').read_bytes() == b'original'
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('exclude', [None, [], ['cache/', '*.tmp', '!keep.tmp']])
def test_read_uses_own_directory_and_exclusions(tmp_path, monkeypatch, exclude):
    """Read the correct directory and exclusions without altering snapshot bytes or isolate ID."""
    expected_exclude = None if exclude is None else exclude.copy()
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), exclude, manager=Mock())
    original_id = isolate.get_id()
    read = Mock(return_value=b'\x00\xffsnapshot')
    monkeypatch.setattr(
        'throng.extensions.directories.isolate.read_directory',
        read,
    )
    try:
        assert isolate.read() is read.return_value
        assert isolate.get_id() == isolate.meta.id == original_id
        read.assert_called_once_with(isolate.path, expected_exclude)
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('change', ['add', 'modify', 'delete'])
def test_read_captures_changes_for_an_independent_isolate(tmp_path, change):
    """Clone current files into an independent isolate with a new identity.

    Compare IDs while both isolates are alive: restoring file state must not
    restore its creator's ID. Later filesystem changes and cleanup remain local.
    """
    (tmp_path / 'file').write_bytes(b'old')
    first = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    original_id = first.get_id()
    try:
        if change == 'add':
            (first.path / 'new').write_bytes(b'new')
        elif change == 'modify':
            (first.path / 'file').write_bytes(b'new')
        else:
            (first.path / 'file').unlink()
        state = first.read()
        assert not first.lock.locked()
        expected = {
            'add': {'file': b'old', 'new': b'new'},
            'modify': {'file': b'new'},
            'delete': {},
        }[change]
        with tarfile.open(fileobj=BytesIO(state)) as archive:
            assert {
                member.name: archive.extractfile(member).read()
                for member in archive.getmembers()
            } == expected
        second = DirectoriesIsolate(state, None, manager=Mock())
        try:
            assert first.get_id() == first.meta.id == original_id
            assert second.get_id() == second.meta.id
            assert second.get_id() != original_id
            assert {
                path.name: path.read_bytes() for path in second.path.iterdir()
            } == expected
            (first.path / 'file').write_bytes(b'changed again')
            first.kill()
            assert {
                path.name: path.read_bytes() for path in second.path.iterdir()
            } == expected
            assert (tmp_path / 'file').read_bytes() == b'old'
        finally:
            second.directory.cleanup()
            if second.lock.locked():
                second.lock.release()
    finally:
        first.directory.cleanup()
        if first.lock.locked():
            first.lock.release()


@pytest.mark.parametrize('created_later', [False, True])
def test_read_excludes_existing_and_new_files(tmp_path, created_later):
    """Apply exclusions to snapshots without filtering the initial extraction."""
    (tmp_path / 'keep').write_bytes(b'keep')
    if not created_later:
        (tmp_path / 'drop.tmp').write_bytes(b'drop')
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), ['*.tmp'], manager=Mock())
    try:
        if created_later:
            (isolate.path / 'drop.tmp').write_bytes(b'drop')
        assert (isolate.path / 'drop.tmp').is_file()
        with tarfile.open(fileobj=BytesIO(isolate.read())) as archive:
            assert archive.getnames() == ['keep']
            assert archive.extractfile('keep').read() == b'keep'
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize(
    'state',
    [b'', b'not an archive', b'file' + bytes(508), b'\x1f\x8bcorrupt'],
)
def test_invalid_state_releases_lock(tmp_path, state):
    """Release the lock and retain the live isolate ID after an invalid archive and a valid retry."""
    valid_state = read_directory(tmp_path, None)
    isolate = DirectoriesIsolate(valid_state, None, manager=Mock())
    original_id = isolate.get_id()
    try:
        with pytest.raises((tarfile.ReadError, EOFError)):
            isolate.set_state(state)
        assert isolate.get_id() == isolate.meta.id == original_id
        assert not isolate.lock.locked()
        assert isolate.used is False
        isolate.set_state(valid_state)
        assert isolate.get_id() == isolate.meta.id == original_id
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('error_type', [OSError, PermissionError])
def test_extraction_error_closes_archive(tmp_path, monkeypatch, error_type):
    """Close the archive and release the lock after extraction fails, preserving the live isolate ID."""
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    original_id = isolate.get_id()
    error = error_type('extraction failed')
    context = MagicMock()
    archive = context.__enter__.return_value
    archive.extractall.side_effect = error
    open_archive = Mock(return_value=context)
    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(
                'throng.extensions.directories.isolate.tarfile.open',
                open_archive,
            )
            with pytest.raises(error_type) as caught:
                isolate.set_state(b'opaque state')
            assert isolate.get_id() == isolate.meta.id == original_id
            assert caught.value is error
            assert open_archive.call_args.kwargs['mode'] == 'r:*'
            assert (
                open_archive.call_args.kwargs['fileobj'].getvalue() == b'opaque state'
            )
            archive.extractall.assert_called_once_with(path=isolate.path)
            context.__exit__.assert_called_once()
            assert context.__exit__.call_args.args[1] is error
            assert not isolate.lock.locked()
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize(
    'command',
    ['', ' ', 'command', 'Привет', 'one\ntwo', '"a b"; x'],
)
@pytest.mark.parametrize('token_kind', ['default', 'active', 'cancelled'])
def test_run_forwards_command_and_token(tmp_path, monkeypatch, command, token_kind):
    """Execute unchanged commands in the temporary directory with cancellation."""
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    run = Mock(return_value=SimpleRunResult(True))
    monkeypatch.setattr('throng.extensions.directories.isolate.run', run)
    token = SimpleToken(cancelled=token_kind == 'cancelled')
    try:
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
            directory=isolate.path,
        )
        assert result is run.return_value
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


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
def test_run_preserves_plugin_result(tmp_path, monkeypatch, outcome):
    """Preserve every plugin result field and the isolate ID for successful or failed commands."""
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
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
    monkeypatch.setattr(
        'throng.extensions.directories.isolate.run',
        Mock(return_value=expected),
    )
    try:
        assert isolate.run('command') is expected
        assert isolate.get_id() == isolate.meta.id == original_id
        assert {name: getattr(expected, name) for name in fields} == fields
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('error_type', [RuntimeError, OSError, KeyboardInterrupt])
def test_execution_error_allows_retry(tmp_path, monkeypatch, error_type):
    """Keep the directory usable and its ID unchanged after an executor exception and a retry."""
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    original_id = isolate.get_id()
    error = error_type('execution failed')
    expected = SimpleRunResult(True)
    run = Mock(side_effect=[error, expected])
    monkeypatch.setattr('throng.extensions.directories.isolate.run', run)
    try:
        with pytest.raises(error_type) as caught:
            isolate.run('failing')
        assert caught.value is error
        assert isolate.get_id() == isolate.meta.id == original_id
        assert not isolate.lock.locked()
        assert isolate.used is False
        assert isolate.run('retry') is expected
        assert isolate.get_id() == isolate.meta.id == original_id
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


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
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    original_id = isolate.get_id()
    run = Mock(return_value=SimpleRunResult(True, returncode, 'installed', stderr))
    monkeypatch.setattr(isolate, 'run', run)
    try:
        assert isolate.install(*packages) is None
        assert isolate.get_id() == isolate.meta.id == original_id
        token = run.call_args_list[0].kwargs['token'] if packages else None
        if packages:
            assert isinstance(token, DefaultToken)
            assert all(entry.kwargs['token'] is token for entry in run.call_args_list)
        assert run.call_args_list == [
            call(f'pip install {package}', token=token) for package in packages
        ]
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('position', [0, 1, 2])
@pytest.mark.parametrize('returncode', [0, 1, None])
def test_install_stops_at_unsuccessful_result(
    tmp_path,
    monkeypatch,
    position,
    returncode,
):
    """Stop at the first failed package and retain the live isolate ID after installation raises."""
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    original_id = isolate.get_id()
    packages = ('one', 'two', 'three')
    run = Mock(
        side_effect=[SimpleRunResult(True)] * position
        + [SimpleRunResult(False, returncode)],
    )
    monkeypatch.setattr(isolate, 'run', run)
    try:
        with pytest.raises(CannotInstallDependencyError):
            isolate.install(*packages)
        assert isolate.get_id() == isolate.meta.id == original_id
        token = run.call_args_list[0].kwargs['token']
        assert isinstance(token, DefaultToken)
        assert all(entry.kwargs['token'] is token for entry in run.call_args_list)
        assert run.call_args_list == [
            call(f'pip install {package}', token=token) for package in packages[: position + 1]
        ]
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('cancel_before_installation', [False, True])
def test_install_stops_when_token_is_cancelled(tmp_path, monkeypatch, cancel_before_installation):
    """Stop before the first or next cancelled package without replacing the live isolate ID."""
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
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
    try:
        with pytest.raises(InterruptedInstallationError, match=match(f'The installation of package {skipped!r} has been cancelled.')):
            isolate.install('first', 'second', token=token)

        assert isolate.get_id() == isolate.meta.id == original_id
        assert run.call_args_list == (
            [] if cancel_before_installation else [call('pip install first', token=token)]
        )
        if not cancel_before_installation:
            assert run.call_args.kwargs['token'] is token
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('position', [0, 1, 2])
@pytest.mark.parametrize('error_type', [RuntimeError, OSError, KeyboardInterrupt])
def test_install_preserves_execution_exception(
    tmp_path,
    monkeypatch,
    position,
    error_type,
):
    """Keep installer exceptions and the isolate ID intact without executing later packages."""
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    original_id = isolate.get_id()
    error = error_type('installer failed')
    run = Mock(side_effect=[SimpleRunResult(True)] * position + [error])
    monkeypatch.setattr(isolate, 'run', run)
    try:
        with pytest.raises(error_type) as caught:
            isolate.install('one', 'two', 'three')
        assert isolate.get_id() == isolate.meta.id == original_id
        assert caught.value is error
        assert run.call_count == position + 1
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('tree', ['empty', 'populated', 'already_removed'])
@pytest.mark.parametrize('repetitions', [1, 3])
def test_kill_removes_only_own_directory(tmp_path, tree, repetitions):
    """Safely repeat cleanup without deleting source files or another isolate."""
    (tmp_path / 'source').write_bytes(b'keep')
    state = read_directory(tmp_path, None)
    first = DirectoriesIsolate(state, None, manager=Mock())
    try:
        second = DirectoriesIsolate(state, None, manager=Mock())
        try:
            (first.path / 'source').unlink()
            if tree == 'populated':
                (first.path / 'nested').mkdir()
                (first.path / 'nested' / 'file').write_bytes(b'data')
            elif tree == 'already_removed':
                rmtree(first.path)
            for _ in range(repetitions):
                assert first.kill() is None
                assert not first.lock.locked()
            first.__del__()
            assert first.used is True
            assert not first.path.exists()
            assert (second.path / 'source').read_bytes() == b'keep'
            assert (tmp_path / 'source').read_bytes() == b'keep'
        finally:
            second.directory.cleanup()
            if second.lock.locked():
                second.lock.release()
    finally:
        first.directory.cleanup()
        if first.lock.locked():
            first.lock.release()


@pytest.mark.parametrize(
    ('operation', 'argument_kind', 'message'),
    [
        ('run', 'command', 'reuse'),
        ('read', 'none', 're-read'),
        ('set_state', 'invalid_state', 'reuse'),
        ('set_state', 'valid_state', 'reuse'),
        ('install', 'one_package', 'reuse'),
        ('install', 'several_packages', 'reuse'),
    ],
)
def test_destroyed_isolate_rejects_work_before_external_calls(
    tmp_path,
    monkeypatch,
    operation,
    argument_kind,
    message,
):
    """Reject destroyed isolates before running, reading, restoring or installing."""
    state = read_directory(tmp_path, None)
    arguments = {
        'command': ('command',),
        'none': (),
        'invalid_state': (b'invalid',),
        'valid_state': (state,),
        'one_package': ('one',),
        'several_packages': ('one', 'two'),
    }[argument_kind]
    isolate = DirectoriesIsolate(state, None, manager=Mock())
    try:
        isolate.kill()
        assert not isolate.lock.locked()
        run, read, open_archive = Mock(), Mock(), Mock()
        monkeypatch.setattr('throng.extensions.directories.isolate.run', run)
        monkeypatch.setattr(
            'throng.extensions.directories.isolate.read_directory',
            read,
        )
        monkeypatch.setattr(
            'throng.extensions.directories.isolate.tarfile.open',
            open_archive,
        )

        with pytest.raises(DirectoryDoesNotExistError, match=message):
            getattr(isolate, operation)(*arguments)

        run.assert_not_called()
        read.assert_not_called()
        open_archive.assert_not_called()
        assert not isolate.path.exists()
        assert not isolate.lock.locked()
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


def test_cleanup_can_be_retried_after_failure(tmp_path, monkeypatch):
    """Report cleanup failure without retaining the lock or preventing a retry."""
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=Mock())
    cleanup = isolate.directory.cleanup
    error = OSError('cleanup failed')
    attempts = Mock(wraps=cleanup, side_effect=[error, DEFAULT])
    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(isolate.directory, 'cleanup', attempts)
            with pytest.raises(OSError, match='cleanup failed') as caught:
                isolate.kill()
            assert caught.value is error
            attempts.assert_called_once_with()
            assert not isolate.lock.locked()
            assert isolate.path.is_dir()
            isolate.kill()
            assert attempts.call_args_list == [call(), call()]
        assert not isolate.path.exists()
        assert isolate.used is True
    finally:
        cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('operation', ['run', 'read', 'set_state', 'kill'])
@pytest.mark.parametrize('fail', [False, True])
def test_operations_hold_and_release_lock(tmp_path, monkeypatch, operation, fail):
    """Protect each directory operation and release the lock on success or failure.

    Live run, read and set_state operations also retain their initial ID on
    either outcome. Successful cleanup must mark the isolate destroyed before
    another worker enters. ID access after kill is outside this test's contract.
    Cleanup bypasses kill and releases leaked locks so a failed assertion cannot hang.
    """
    state = read_directory(tmp_path, None)
    isolate = DirectoriesIsolate(state, None, manager=Mock())
    original_id = isolate.get_id()
    error = OSError('operation failed')
    lock = isolate.lock
    observed_lock = MagicMock(wraps=lock)

    def acquire():
        assert lock.acquire(timeout=5), 'The isolate lock was not released.'

    def release(*_args):
        try:
            if operation == 'kill' and not fail:
                assert isolate.used is True
        finally:
            lock.release()

    observed_lock.__enter__.side_effect = acquire
    observed_lock.__exit__.side_effect = release
    monkeypatch.setattr(isolate, 'lock', observed_lock)

    def dependency(*_args, **_kwargs):
        assert isolate.lock.locked()
        if fail:
            raise error
        return b'state' if operation == 'read' else SimpleRunResult(True)

    try:
        assert not isolate.lock.locked()
        with monkeypatch.context() as patcher:
            if operation == 'kill':
                patcher.setattr(isolate.directory, 'cleanup', dependency)
            else:
                target = {
                    'run': 'throng.extensions.directories.isolate.run',
                    'read': 'throng.extensions.directories.isolate.read_directory',
                    'set_state': 'tarfile.TarFile.extractall',
                }[operation]
                patcher.setattr(target, dependency)
            arguments = {
                'run': ('command',),
                'read': (),
                'set_state': (state,),
                'kill': (),
            }[operation]
            expectation = (
                pytest.raises(OSError, match='operation failed')
                if fail
                else nullcontext()
            )
            with expectation as caught:
                getattr(isolate, operation)(*arguments)
            if fail:
                assert caught.value is error
            if operation != 'kill':
                assert isolate.get_id() == isolate.meta.id == original_id
            assert not isolate.lock.locked()
    finally:
        isolate.directory.cleanup()
        if isolate.lock.locked():
            isolate.lock.release()


@pytest.mark.parametrize('same_state', [False, True])
def test_isolates_have_independent_locks(tmp_path, same_state):
    """Keep separate isolates independently lockable regardless of snapshot contents."""
    state = read_directory(tmp_path, None)
    first = DirectoriesIsolate(state, None, manager=Mock())
    try:
        if not same_state:
            (tmp_path / 'new').write_bytes(b'different snapshot')
            state = read_directory(tmp_path, None)
        second = DirectoriesIsolate(state, None, manager=Mock())
        try:
            assert first.lock is not second.lock
            assert not first.lock.locked()
            assert not second.lock.locked()
            with first.lock:
                assert not second.lock.locked()
        finally:
            second.directory.cleanup()
            if second.lock.locked():
                second.lock.release()
    finally:
        first.directory.cleanup()
        if first.lock.locked():
            first.lock.release()


@pytest.mark.parametrize('operation', ['run', 'read', 'set_state'])
@pytest.mark.parametrize('kill_first', [False, True])
def test_operations_and_kill_share_lock(tmp_path, monkeypatch, operation, kill_first):
    """Serialize work and cleanup, rejecting operations queued behind kill.

    Events confirm the second operation attempts entry while the first holds the lock.
    Acquisition times out so a leaked lock fails instead of blocking pool shutdown.
    Final cleanup bypasses tested methods and releases any leaked lock after workers stop.
    """
    state = read_directory(tmp_path, None)
    isolate = DirectoriesIsolate(state, None, manager=Mock())
    lock, cleanup = isolate.lock, isolate.directory.cleanup
    entered, second_attempted, release = (Event() for _ in range(3))
    observed_lock = MagicMock()

    def acquire():
        if entered.is_set():
            second_attempted.set()
        assert lock.acquire(timeout=5), 'The isolate lock was not released.'

    observed_lock.__enter__.side_effect = acquire
    observed_lock.__exit__.side_effect = lambda *_args: lock.release()
    monkeypatch.setattr(isolate, 'lock', observed_lock)

    dependency = Mock(
        return_value=b'state' if operation == 'read' else SimpleRunResult(True),
    )

    def hold_first(*_args, **_kwargs):
        entered.set()
        assert release.wait(5)
        assert isolate.path.is_dir()
        return cleanup() if kill_first else dependency.return_value

    try:
        with monkeypatch.context() as patcher:
            if kill_first:
                patcher.setattr(isolate.directory, 'cleanup', hold_first)
            else:
                dependency.side_effect = hold_first
            target = {
                'run': 'throng.extensions.directories.isolate.run',
                'read': 'throng.extensions.directories.isolate.read_directory',
                'set_state': 'tarfile.TarFile.extractall',
            }[operation]
            patcher.setattr(target, dependency)
            arguments = {'run': ('command',), 'read': (), 'set_state': (state,)}[
                operation
            ]
            with ThreadPoolExecutor(max_workers=2) as pool:
                work = getattr(isolate, operation)
                first = (
                    pool.submit(isolate.kill)
                    if kill_first
                    else pool.submit(work, *arguments)
                )
                try:
                    assert entered.wait(5)
                    second = (
                        pool.submit(work, *arguments)
                        if kill_first
                        else pool.submit(isolate.kill)
                    )
                    assert second_attempted.wait(5)
                    assert not second.done()
                finally:
                    release.set()
                first.result(timeout=5)
                with (
                    pytest.raises(DirectoryDoesNotExistError)
                    if kill_first
                    else nullcontext()
                ):
                    second.result(timeout=5)
                assert dependency.call_count == (0 if kill_first else 1)
        assert not isolate.path.exists()
        assert isolate.used is True
        assert not lock.locked()
    finally:
        isolate.directory.cleanup()
        if lock.locked():
            lock.release()


def test_constructor_requires_keyword_only_manager(tmp_path, monkeypatch):
    """Reject an isolate built without the manager keyword and refuse positional wiring.

    The manager is the isolate's only source of the Python declaration, so it
    must be mandatory and keyword-only. Argument binding fails before the
    constructor body, so no temporary directory may be allocated; the
    half-constructed instance's destructor prints an ignored AttributeError —
    known noise of this failure mode, swallowed here instead of asserted.
    Every existing test passes the keyword explicitly, so the signature
    itself is pinned.
    """
    parameter = inspect.signature(DirectoriesIsolate.__init__).parameters['manager']
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty

    state = read_directory(tmp_path, None)
    allocated = []
    monkeypatch.setattr('throng.extensions.directories.isolate.TemporaryDirectory', lambda: allocated.append(True))
    ignored = []
    original_hook = sys.unraisablehook
    sys.unraisablehook = ignored.append
    try:
        with pytest.raises(TypeError, match='missing 1 required keyword-only argument'):
            DirectoriesIsolate(state, None)
        with pytest.raises(TypeError, match='positional arguments but 4 were given'):
            DirectoriesIsolate(state, None, Mock())
    finally:
        sys.unraisablehook = original_hook

    assert allocated == []


def test_destroyed_isolate_still_reports_declaration(tmp_path, monkeypatch):
    """Keep answering get_python() after kill() destroyed the isolate's directory.

    The declaration is manager metadata, not isolate resource: destroying the
    directory must not silence it, and answering must not take the lock. The
    existing destroyed-isolate test pins DirectoryDoesNotExistError for real
    work (run/read/set_state/install); this pins that get_python()
    deliberately stays outside that gate.
    """
    manager = Mock()
    manager.get_python.return_value = '/manager/python'
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=manager)
    observed_lock = MagicMock()
    monkeypatch.setattr(isolate, 'lock', observed_lock)

    isolate.kill()
    assert isolate.used is True
    assert not isolate.path.exists()
    observed_lock.reset_mock()

    assert isolate.get_python() == '/manager/python'
    assert isolate.get_python() == '/manager/python'
    assert observed_lock.mock_calls == []


def test_get_python_does_not_acquire_lock(tmp_path, monkeypatch):
    """Answer get_python() without touching the isolate's lock.

    Locking a metadata question would serialize it behind real work; the
    trace lock proves the delegation stays lock-free.
    """
    manager = Mock()
    manager.get_python.return_value = '/manager/python'
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=manager)
    observed_lock = MagicMock()
    monkeypatch.setattr(isolate, 'lock', observed_lock)

    assert isolate.get_python() == '/manager/python'
    assert isolate.get_python() == '/manager/python'
    assert observed_lock.mock_calls == []


def test_get_python_does_not_read_state_or_spawn(tmp_path, monkeypatch):
    """Answer get_python() without reading the snapshot, touching files or running commands.

    The declaration is manager metadata; deriving it from the snapshot or the
    directory would make a cheap question do real I/O. Every channel — the
    isolate's read helpers, tar extraction, subprocesses, filesystem entry
    points and the manager's state hooks — is blocked with an AssertionError
    so any reach for it fails the test instead of silently answering.
    """
    manager = Mock()
    manager.get_python.return_value = '/manager/python'
    monkeypatch.setattr(manager, 'read', Mock(side_effect=AssertionError('manager.read must not be called')))
    monkeypatch.setattr(manager, '_get', Mock(side_effect=AssertionError('manager._get must not be called')))
    isolate = DirectoriesIsolate(read_directory(tmp_path, None), None, manager=manager)
    operations = {
        name: Mock(side_effect=AssertionError(f'Unexpected access: {name}'))
        for name in (
            'builtins.open',
            'io.open',
            'os.scandir',
            'os.listdir',
            'tarfile.open',
            'tarfile.TarFile.extractall',
            'throng.extensions.directories.isolate.read_directory',
            'throng.extensions.directories.isolate.run',
        )
    }
    with monkeypatch.context() as patcher:
        for name, spy in operations.items():
            patcher.setattr(name, spy)
        assert isolate.get_python() == '/manager/python'
    for spy in operations.values():
        spy.assert_not_called()
