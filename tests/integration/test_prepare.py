import os
import shlex
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from importlib import import_module
from pathlib import Path
from shutil import rmtree, which
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import Mock

import pytest
from cantok import ConditionToken, DefaultToken, SimpleToken
from full_match import match

from throng import directories, throng
from throng.abstracts.results import SimpleRunResult
from throng.errors import (
    CannotInstallDependencyError,
    InterruptedChainError,
    InterruptedInstallationError,
    NotSuccessfulRunError,
    PreparationCommandFailedError,
)
from throng.extensions.directories.errors import DirectoryDoesNotExistError

PREPARATION_FAILURE_MESSAGE = 'Failed to execute the isolate preparation commands.'


def run_python_command(source):
    return shlex.join([Path(sys.executable).as_posix(), '-c', source])


def record_created_isolates(monkeypatch, manager):
    """Retain isolates and record explicit cleanup before destructors can mask omissions."""
    original = manager._get
    created = []

    def create(state, **kwargs):
        isolate = original(state, **kwargs)
        monkeypatch.setattr(isolate, 'kill', Mock(wraps=isolate.kill))
        created.append((isolate, kwargs['token']))
        return isolate

    monkeypatch.setattr(manager, '_get', create)
    return created


@pytest.fixture
def recorded_executions(monkeypatch, builtin_plugin_name):
    module = import_module(f'throng.extensions.{builtin_plugin_name}.isolate')
    original = module.run
    calls = []

    def execute(command, **kwargs):
        result = original(command, **kwargs)
        calls.append((command, kwargs['directory'], result))
        return result

    monkeypatch.setattr(module, 'run', execute)
    return calls


@pytest.mark.parametrize('operation', ['get', 'scope', 'run', 'chain'])
def test_packages_run_before_prepare_for_every_builtin_isolate(  # noqa: PLR0915
    tmp_path, monkeypatch, builtin_plugin_name, request, operation,
):
    """Install in each new isolate before setup and later user execution."""
    calls = []
    get_token = SimpleToken()
    user_token = get_token if operation in ('run', 'chain') else SimpleToken()
    user_commands = ['work', 'more'] if operation == 'chain' else ['work']
    module = import_module(f'throng.extensions.{builtin_plugin_name}.isolate')
    allocated = []

    if builtin_plugin_name == 'directories':
        def allocate():
            directory = TemporaryDirectory()
            allocated.append(directory)
            request.addfinalizer(directory.cleanup)
            return directory

        monkeypatch.setattr(module, 'TemporaryDirectory', allocate)

    def execute(command, **kwargs):
        calls.append((command, Path(kwargs['directory']), kwargs['token']))
        return SimpleRunResult(True)

    monkeypatch.setattr(module, 'run', execute)
    packages = ['first', 'second']
    manager = throng(tmp_path, prepare=['setup'], packages=packages)[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)
    state = manager.read()

    for _ in range(2):
        if operation == 'get':
            isolate = manager.get(state, token=get_token)
            try:
                assert isolate.run('work', token=user_token).success
            finally:
                isolate.kill()
        elif operation == 'scope':
            with manager.scope(token=get_token) as isolate:
                assert isolate.run('work', token=user_token).success
        elif operation == 'run':
            assert manager.run('work', token=get_token).success
        else:
            results = manager.chain(*user_commands, token=get_token)
            assert [result.success for result in results] == [True, True]

    assert len(created) == 2
    assert all(passed is get_token for _, passed in created)
    for isolate, _ in created:
        isolate.kill.assert_called_once_with()
    paths = [isolate.path for isolate, _ in created]
    expected_commands = ['pip install first', 'pip install second', 'setup', *user_commands]
    assert [command for command, _, _ in calls] == expected_commands * 2
    for index, path in enumerate(paths):
        executions = calls[index * len(expected_commands):(index + 1) * len(expected_commands)]
        assert all(directory == path for _, directory, _ in executions)
        assert all(passed is get_token for _, _, passed in executions[:3])
        assert all(passed is user_token for _, _, passed in executions[3:])
    assert packages == ['first', 'second']
    if builtin_plugin_name == 'local':
        assert paths == [tmp_path, tmp_path]
        assert not manager.lock.locked()
    else:
        assert len(allocated) == 2
        assert paths == [Path(directory.name) for directory in allocated]
        assert paths[0] != paths[1]
        assert not any(path.exists() for path in paths)
        for isolate, _ in created:
            with pytest.raises(DirectoryDoesNotExistError):
                isolate.run('must not run after cleanup')


@pytest.mark.parametrize('operation', ['scope', 'run', 'chain'])
def test_builtin_convenience_paths_install_packages_before_use(
    tmp_path, monkeypatch, builtin_plugin_name, operation, request,
):
    """Install packages when isolates are opened through every public lifecycle path."""
    calls = []
    module = import_module(f'throng.extensions.{builtin_plugin_name}.isolate')
    allocated = []

    if builtin_plugin_name == 'directories':
        def allocate():
            temporary = TemporaryDirectory()
            allocated.append(temporary)
            request.addfinalizer(temporary.cleanup)
            return temporary

        monkeypatch.setattr(module, 'TemporaryDirectory', allocate)

    def execute(command, **kwargs):
        calls.append((command, Path(kwargs['directory'])))
        return SimpleRunResult(True)

    monkeypatch.setattr(module, 'run', execute)
    manager = throng(tmp_path, packages=['package'], prepare=['setup'])[builtin_plugin_name]

    if operation == 'scope':
        with manager.scope as isolate:
            assert isolate.run('work').success
    elif operation == 'run':
        assert manager.run('work').success
    else:
        assert [result.success for result in manager.chain('work', 'more')] == [True, True]

    expected = ['pip install package', 'setup', 'work']
    if operation == 'chain':
        expected.append('more')
    assert [command for command, _ in calls] == expected
    assert len({directory for _, directory in calls}) == 1
    directory = calls[0][1]
    if builtin_plugin_name == 'local':
        assert directory == tmp_path
        assert not manager.lock.locked()
    else:
        assert len(allocated) == 1
        assert directory == Path(allocated[0].name)
        assert not directory.exists()


@pytest.mark.parametrize('operation', ['get', 'run'])
def test_failed_prepare_after_successful_package_install_cleans_up(
    tmp_path, monkeypatch, builtin_plugin_name, operation, request,
):
    """Keep preparation failure handling intact after installation has succeeded."""
    commands = []
    directories = []
    failed_result = SimpleRunResult(False, 17, 'setup output', 'setup diagnostic')
    module = import_module(f'throng.extensions.{builtin_plugin_name}.isolate')
    allocated = []

    if builtin_plugin_name == 'directories':
        def allocate():
            directory = TemporaryDirectory()
            allocated.append(directory)
            request.addfinalizer(directory.cleanup)
            return directory

        monkeypatch.setattr(module, 'TemporaryDirectory', allocate)

    def execute(command, **kwargs):
        commands.append(command)
        directories.append(Path(kwargs['directory']))
        return failed_result if command == 'fail setup' else SimpleRunResult(True)

    monkeypatch.setattr(module, 'run', execute)
    manager = throng(
        tmp_path, packages=['package'], prepare=['fail setup', 'must not prepare'],
    )[builtin_plugin_name]

    def invoke():
        if operation == 'get':
            return manager.get(manager.read())
        return manager.run('must not run')

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
        invoke()

    assert commands == ['pip install package', 'fail setup']
    cause = caught.value.__cause__
    assert isinstance(cause, NotSuccessfulRunError)
    assert cause.result is failed_result
    assert failed_result.returncode == 17
    assert failed_result.stderr == 'setup diagnostic'
    if builtin_plugin_name == 'local':
        assert directories == [tmp_path, tmp_path]
        assert not manager.lock.locked()
    else:
        assert len(allocated) == 1
        directory = Path(allocated[0].name)
        assert directories == [directory, directory]
        assert not directory.exists()


@pytest.mark.skipif(os.name == 'nt', reason='Requires a POSIX executable pip shim')
def test_builtin_packages_execute_real_process_before_prepare_with_snapshot(
    tmp_path, monkeypatch, builtin_plugin_name,
):
    """Run a local pip shim through suby and let setup inspect its actual output."""
    (tmp_path / 'seed').write_text('saved')
    bin_path = tmp_path / 'bin'
    bin_path.mkdir()
    helper = bin_path / 'fake_pip.py'
    helper.write_text(
        'from pathlib import Path\n'
        'import sys\n'
        "assert sys.argv[1] == 'install'\n"
        "with Path('installed').open('a') as marker:\n"
        "    marker.write(sys.argv[2] + '\\n')\n",
    )
    fake_pip = bin_path / 'pip'
    fake_pip.write_text(
        '#!/bin/sh\n'
        f'exec {shlex.quote(sys.executable)} {shlex.quote(str(helper))} "$@"\n',
    )
    fake_pip.chmod(0o755)
    monkeypatch.setenv('PATH', str(bin_path))
    assert which('pip') == str(fake_pip)
    expected_seed = 'live' if builtin_plugin_name == 'local' else 'saved'
    prepare = run_python_command(
        "from pathlib import Path; "
        "assert Path('installed').read_text() == 'first\\nsecond\\n'; "
        f"assert Path('seed').read_text() == {expected_seed!r}; "
        "Path('ready').write_text('prepared')",
    )
    manager = throng(tmp_path, packages=['first', 'second'], prepare=[prepare])[builtin_plugin_name]
    state = manager.read()
    (tmp_path / 'seed').write_text('live')

    isolate = manager.get(state)
    try:
        assert (isolate.path / 'installed').read_text() == 'first\nsecond\n'
        assert (isolate.path / 'ready').read_text() == 'prepared'
        assert (isolate.path / 'seed').read_text() == expected_seed
    finally:
        isolate.kill()

    assert (tmp_path / 'installed').exists() is (builtin_plugin_name == 'local')
    assert (tmp_path / 'ready').exists() is (builtin_plugin_name == 'local')
    if builtin_plugin_name == 'directories':
        assert not isolate.path.exists()


@pytest.mark.skipif(os.name == 'nt', reason='Requires a POSIX executable pip shim')
def test_prepare_and_packages_keep_declaration(tmp_path, monkeypatch, builtin_plugin_name):
    """Keep the declaration intact through a real package install and prepare step.

    manager.get() installs packages and runs prepare before returning the
    isolate, so a declaration cached or disturbed during construction would
    break here. The prepare command is itself built from the manager's declared
    python — a circular check that the declaration is usable at the preparation
    stage — and the isolate must still report it afterwards.
    """
    bin_path = tmp_path / 'bin'
    bin_path.mkdir()
    helper = bin_path / 'fake_pip.py'
    helper.write_text(
        'from pathlib import Path\n'
        'import sys\n'
        "assert sys.argv[1] == 'install'\n"
        "with Path('installed').open('a') as marker:\n"
        "    marker.write(sys.argv[2] + '\\n')\n",
    )
    fake_pip = bin_path / 'pip'
    fake_pip.write_text(
        '#!/bin/sh\n'
        f'exec {shlex.quote(sys.executable)} {shlex.quote(str(helper))} "$@"\n',
    )
    fake_pip.chmod(0o755)
    monkeypatch.setenv('PATH', str(bin_path))
    assert which('pip') == str(fake_pip)

    declared_python = throng(tmp_path)[builtin_plugin_name].get_python()
    prepare = shlex.join([declared_python, '-c', "from pathlib import Path; Path('prepared').write_text('ok')"])
    manager = throng(tmp_path, packages=['first'], prepare=[prepare])[builtin_plugin_name]
    state = manager.read()

    isolate = manager.get(state)
    try:
        assert (isolate.path / 'installed').read_text() == 'first\n'
        assert (isolate.path / 'prepared').read_text() == 'ok'
        assert isolate.get_python() == manager.get_python() == declared_python
    finally:
        isolate.kill()


@pytest.mark.parametrize('failed_position', [0, 1])
def test_failed_package_stops_builtin_setup_and_keeps_pip_diagnostics(
    tmp_path, monkeypatch, builtin_plugin_name, failed_position, request,
):
    """Stop on the first failed pip result, retain it, and release the isolate."""
    (tmp_path / 'seed').write_text('original')
    commands = []
    directories = []
    token = SimpleToken()
    failed_result = SimpleRunResult(False, 17, 'pip stdout', 'pip stderr')
    module = import_module(f'throng.extensions.{builtin_plugin_name}.isolate')
    allocated = []

    if builtin_plugin_name == 'directories':
        def allocate():
            directory = TemporaryDirectory()
            allocated.append(directory)
            request.addfinalizer(directory.cleanup)
            return directory

        monkeypatch.setattr(module, 'TemporaryDirectory', allocate)

    def execute(command, **kwargs):
        commands.append(command)
        directories.append(Path(kwargs['directory']))
        assert kwargs['token'] is token
        assert kwargs['catch_output'] is True
        assert kwargs['catch_exceptions'] is True
        return failed_result if len(commands) == failed_position + 1 else SimpleRunResult(True)

    monkeypatch.setattr(module, 'run', execute)
    manager = throng(tmp_path, prepare=['must not prepare'], packages=['first', 'second', 'third'])[builtin_plugin_name]
    failed_package = ['first', 'second'][failed_position]

    with pytest.raises(InterruptedInstallationError, match=match(f'The installation of package {failed_package!r} failed.')) as caught:
        manager.get(manager.read(), token=token)

    assert commands == ['pip install first', 'pip install second'][:failed_position + 1]
    assert caught.value.__suppress_context__ is True
    cause = caught.value.__cause__
    assert isinstance(cause, CannotInstallDependencyError)
    assert cause.result is failed_result
    assert cause.result.returncode == 17
    assert cause.result.stdout == 'pip stdout'
    assert cause.result.stderr == 'pip stderr'
    assert (tmp_path / 'seed').read_text() == 'original'
    if builtin_plugin_name == 'local':
        assert directories == [tmp_path] * len(commands)
        assert not manager.lock.locked()
    else:
        assert len(allocated) == 1
        path = Path(allocated[0].name)
        assert directories == [path] * len(commands)
        assert not path.exists()


@pytest.mark.parametrize('operation', ['get', 'scope', 'run', 'chain'])
@pytest.mark.parametrize('completed_before_cancellation', [0, 1])
def test_cancelled_package_installation_cleans_up_builtin_isolate(  # noqa: PLR0913
    tmp_path, monkeypatch, builtin_plugin_name, completed_before_cancellation, request, operation,
):
    """Honor cancellation before pip or between packages, then clean up."""
    token = SimpleToken(cancelled=completed_before_cancellation == 0)
    commands = []
    directories = []
    module = import_module(f'throng.extensions.{builtin_plugin_name}.isolate')
    allocated = []

    if builtin_plugin_name == 'directories':
        def allocate():
            directory = TemporaryDirectory()
            allocated.append(directory)
            request.addfinalizer(directory.cleanup)
            return directory

        monkeypatch.setattr(module, 'TemporaryDirectory', allocate)

    def execute(command, **kwargs):
        commands.append(command)
        directories.append(Path(kwargs['directory']))
        assert kwargs['token'] is token
        token.cancel()
        return SimpleRunResult(True)

    monkeypatch.setattr(module, 'run', execute)
    manager = throng(tmp_path, prepare=['must not prepare'], packages=['first', 'second'])[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def invoke():
        if operation == 'get':
            manager.get(manager.read(), token=token)
        elif operation == 'scope':
            with manager.scope(token=token):
                pytest.fail('Cancelled installation must prevent context entry.')
        else:
            getattr(manager, operation)('must not run', token=token)

    skipped = 'second' if completed_before_cancellation else 'first'
    with pytest.raises(InterruptedInstallationError, match=match(f'The installation of package {skipped!r} has been cancelled.')) as caught:
        invoke()

    assert commands == (['pip install first'] if completed_before_cancellation else [])
    assert isinstance(caught.value.__cause__, InterruptedInstallationError)
    assert len(created) == 1
    isolate, creation_token = created[0]
    assert creation_token is token
    isolate.kill.assert_called_once_with()
    assert (tmp_path / 'must not prepare').exists() is False
    if builtin_plugin_name == 'local':
        assert directories == [tmp_path] * len(commands)
        assert not manager.lock.locked()
    else:
        assert len(allocated) == 1
        path = Path(allocated[0].name)
        assert directories == [path] * len(commands)
        assert not path.exists()


@pytest.mark.parametrize('factory', ['slot', 'direct'])
@pytest.mark.parametrize('setting', ['omitted', 'none', 'empty'])
def test_optional_prepare(tmp_path, builtin_plugin_name, factory, setting, recorded_executions):
    """Accept omitted, None and empty preparation without executing anything."""
    options = {'omitted': {}, 'none': {'prepare': None}, 'empty': {'prepare': []}}[
        setting
    ]
    if factory == 'slot':
        manager = throng(tmp_path, **options)[builtin_plugin_name]
    else:
        manager = getattr(import_module('throng.extensions.plugins'), builtin_plugin_name)(
            tmp_path, **options,
        )
    state = manager.read()
    isolate = manager.get(state)
    try:
        assert recorded_executions == []
        assert list(isolate.path.iterdir()) == []
    finally:
        isolate.kill()


@pytest.mark.parametrize('factory', ['slot', 'direct'])
@pytest.mark.parametrize('operation', ['get', 'scope', 'run', 'chain'])
def test_prepare_finishes_in_order_before_use(
    tmp_path, builtin_plugin_name, factory, operation, recorded_executions,
):
    """Finish ordered preparation in the isolate before returning it or running user commands."""
    source = tmp_path / 'source with spaces'
    source.mkdir()
    (source / 'seed').write_text('initial')
    (source / 'ignored.tmp').write_text('excluded')
    first = run_python_command(
        "from pathlib import Path; Path('prepared').write_text(Path('seed').read_text() + ':1')",
    )
    append = run_python_command(
        "from pathlib import Path; p = Path('prepared'); p.write_text(p.read_text() + ':2')",
    )
    prepare = [first, append, append]
    original_prepare = list(prepare)
    if factory == 'slot':
        manager = throng(source, ['*.tmp'], prepare)[builtin_plugin_name]
    else:
        manager = getattr(import_module('throng.extensions.plugins'), builtin_plugin_name)(
            source, prepare=prepare, exclude=['*.tmp'],
        )
    state = manager.read()
    assert recorded_executions == []
    assert not (source / 'prepared').exists()
    read = run_python_command(
        "from pathlib import Path; print(Path('prepared').read_text())",
    )

    def check_isolate(isolate):
        assert [command for command, _, _ in recorded_executions] == prepare
        assert (isolate.path / 'prepared').read_text() == 'initial:1:2:2'
        assert (isolate.path / 'ignored.tmp').exists() is (builtin_plugin_name == 'local')

    if operation == 'get':
        isolate = manager.get(state)
        try:
            check_isolate(isolate)
            result = isolate.run(read)
        finally:
            isolate.kill()
    elif operation == 'scope':
        with manager.scope as isolate:
            check_isolate(isolate)
            result = isolate.run(read)
    elif operation == 'run':
        result = manager.run(read)
    else:
        results = manager.chain(read, read)
        assert len(results) == 2
        assert all(result.stdout == 'initial:1:2:2\n' for result in results)
        result = results[-1]
    assert result.success
    assert result.stdout == 'initial:1:2:2\n'
    assert [command for command, _, _ in recorded_executions] == prepare + [read] * (
        2 if operation == 'chain' else 1
    )
    assert all(result.success for _, _, result in recorded_executions)
    assert len({directory for _, directory, _ in recorded_executions}) == 1
    directory = recorded_executions[0][1]
    assert directory.exists() is (builtin_plugin_name == 'local')
    assert (source / 'prepared').exists() is (builtin_plugin_name == 'local')
    assert prepare == original_prepare


@pytest.mark.parametrize('reuse', [False, True])
@pytest.mark.parametrize('batched', [False, True], ids=['run', 'run-many'])
def test_pool_series_shares_one_isolate(tmp_path, reuse, batched):
    """Share files within a series and carry them across jobs when the pool reuses the isolate."""
    manager = directories(tmp_path)
    prepare = run_python_command("from pathlib import Path; Path('prepared').write_text('ready'); print(Path.cwd())")
    read = run_python_command("from pathlib import Path; p = Path('prepared'); print(Path.cwd()); print(p.read_text() if p.exists() else 'missing')")

    pool = manager.pool(size=1, reuse=reuse)
    try:
        if batched:
            series_results, following_results = pool.run_many([[prepare, read], read])
        else:
            future = pool.run([prepare, read])
            following = pool.run(read)
            pool.queue.join()
            assert future.done.is_set()
            assert future.exception is None
            assert following.done.is_set()
            assert following.exception is None
            series_results, following_results = future.results, following.results
    finally:
        pool.kill()

    assert [result.success for result in series_results] == [True, True]
    directory = series_results[0].stdout.strip()
    assert series_results[1].stdout.splitlines() == [directory, 'ready']
    assert [result.success for result in following_results] == [True]
    following_directory, contents = following_results[0].stdout.splitlines()
    assert contents == ('ready' if reuse else 'missing')
    assert (following_directory == directory) is reuse
    assert not Path(directory).exists()
    assert not Path(following_directory).exists()


def test_pool_run_many_rolls_back_after_failed_pytest(tmp_path):
    """Return pytest's nonzero exit code and run rollback before the next job reuses the isolate."""
    (tmp_path / 'test_mutant.py').write_text(
        "from pathlib import Path\n\ndef test_original_state():\n    assert not Path('mutated').exists()\n",
        encoding='utf-8',
    )
    manager = directories(tmp_path)
    apply = run_python_command("from pathlib import Path; Path('mutated').touch()")
    run_tests = shlex.join([Path(sys.executable).as_posix(), '-m', 'pytest', '-q', '--color=no', 'test_mutant.py'])
    rollback = run_python_command("from pathlib import Path; Path('mutated').unlink(); print('rolled back')")
    read_state = run_python_command("from pathlib import Path; print(Path('mutated').exists())")

    pool = manager.pool(size=1, reuse=True)
    try:
        series, following = pool.run_many([[apply, run_tests, rollback], read_state])
    finally:
        pool.kill()

    assert [result.success for result in series] == [True, False, True]
    assert [result.returncode for result in series] == [0, 1, 0]
    assert 'test_original_state' in series[1].stdout
    assert series[2].stdout == 'rolled back\n'
    assert [result.success for result in following] == [True]
    assert following[0].stdout == 'False\n'


def test_prepare_runs_for_each_new_isolate(tmp_path, builtin_plugin_name, recorded_executions):
    """Prepare each new isolate once without rerunning preparation for later commands."""
    command = run_python_command(
        "from pathlib import Path; p = Path('count'); p.write_text((p.read_text() if p.exists() else '') + 'x')",
    )
    manager = throng(tmp_path, prepare=[command])[builtin_plugin_name]
    state = manager.read()
    first = manager.get(state)
    try:
        assert (first.path / 'count').read_text() == 'x'
        second = manager.get(state)
        try:
            assert second is not first
            assert (second.path / 'count').read_text() == (
                'xx' if builtin_plugin_name == 'local' else 'x'
            )
            assert [entry[0] for entry in recorded_executions] == [command, command]
            first.run(run_python_command('pass'))
            assert len(recorded_executions) == 3
        finally:
            second.kill()
    finally:
        first.kill()


@pytest.mark.parametrize('execution', [('run', False), ('run', True), ('chain', False), ('chain', True)])
@pytest.mark.parametrize('exception_mode', ['omitted', 'false', 'true', 'class', 'instance'])
def test_prepared_builtin_execution_applies_exception_policy(
    tmp_path, builtin_plugin_name, execution, exception_mode, recorded_executions,
):
    """Apply the failure policy to real commands after preparation and always release resources."""
    method, success = execution
    prepare = run_python_command(
        "from pathlib import Path; p = Path('ready'); assert not p.exists(); p.write_text('prepared')",
    )
    check_prepared = "from pathlib import Path; assert Path('ready').read_text() == 'prepared'; "
    first = run_python_command(check_prepared + "print('first')")
    command = run_python_command(
        check_prepared + "import sys; print('output'); print('diagnostic', file=sys.stderr); "
        + f'raise SystemExit({0 if success else 7})',
    )
    last = run_python_command(check_prepared + "Path('last').write_text('executed')")
    commands = [command] if method == 'run' else [first, command, last]
    custom_error = ValueError('custom failure')
    options = {
        'omitted': {},
        'false': {'exception': False},
        'true': {'exception': True},
        'class': {'exception': ValueError},
        'instance': {'exception': custom_error},
    }[exception_mode]
    should_raise = not success and exception_mode not in ('omitted', 'false')
    error_type = NotSuccessfulRunError if exception_mode == 'true' else ValueError
    expectation = pytest.raises(error_type) if should_raise else nullcontext()
    manager = throng(tmp_path, prepare=[prepare])[builtin_plugin_name]

    with expectation as caught:
        actual = getattr(manager, method)(*commands, **options)

    expected_commands = commands[:-1] if should_raise and method == 'chain' else commands
    assert [entry[0] for entry in recorded_executions] == [prepare, *expected_commands]
    command_result = next(result for executed, _, result in recorded_executions if executed == command)
    assert command_result.success is success
    assert command_result.returncode == (0 if success else 7)
    assert command_result.stdout == 'output\n'
    assert command_result.stderr == 'diagnostic\n'
    assert recorded_executions[0][2].success is True
    if should_raise:
        if exception_mode == 'true':
            assert caught.value.result is command_result
        elif exception_mode == 'instance':
            assert caught.value is custom_error
        else:
            assert repr(command) in str(caught.value)
            assert 'return code 7' in str(caught.value)
    else:
        results = [actual] if method == 'run' else actual
        assert len(results) == len(commands)
        assert all(
            result is entry[2] for result, entry in zip(results, recorded_executions[1:])
        )
        if method == 'chain':
            assert results[0].success is True
            assert results[-1].success is True
    directory = recorded_executions[0][1]
    assert all(entry[1] == directory for entry in recorded_executions)
    assert directory.exists() is (builtin_plugin_name == 'local')
    assert (tmp_path / 'ready').exists() is (builtin_plugin_name == 'local')
    assert (tmp_path / 'last').exists() is (
        builtin_plugin_name == 'local' and method == 'chain' and not should_raise
    )


@pytest.mark.parametrize('method', ['run', 'chain'])
@pytest.mark.parametrize('success', [False, True])
def test_prepare_and_user_output_is_captured(tmp_path, builtin_plugin_name, method, success, capfd):
    """Keep both preparation and user output off the caller's streams, including on failure."""
    prepare = run_python_command(
        "import sys; print('prepare output'); print('prepare diagnostic', file=sys.stderr)",
    )
    command = run_python_command(
        "import sys; print('user output'); print('user diagnostic', file=sys.stderr); "
        + f'raise SystemExit({0 if success else 7})',
    )
    manager = throng(tmp_path, prepare=[prepare])[builtin_plugin_name]
    expectation = nullcontext() if success else pytest.raises(NotSuccessfulRunError)

    with expectation as caught:
        actual = getattr(manager, method)(command, exception=True)

    if success:
        result = actual if method == 'run' else actual[0]
    else:
        result = caught.value.result
    assert result.stdout == 'user output\n'
    assert result.stderr == 'user diagnostic\n'
    assert capfd.readouterr() == ('', '')


@pytest.mark.parametrize(
    ('stage', 'completed_before_cancellation', 'commands'),
    [
        ('installation', 0, ('work', 'more')),
        ('installation', 1, ('work', 'more')),
        ('preparation', 0, ('work', 'more')),
        ('preparation', 1, ('work', 'more')),
        ('after_installation', 1, ()),
        ('after_installation', 1, ('work', 'more')),
    ],
)
@pytest.mark.parametrize('exception', [False, True, ValueError, ValueError('custom')])
def test_closed_chain_setup_cancellation_ignores_user_exception_policy(  # noqa: PLR0913
    tmp_path, monkeypatch, builtin_plugin_name, stage, completed_before_cancellation, commands, exception,
):
    """Keep setup cancellation and its cause independent of the user-command policy."""
    token = SimpleToken(cancelled=completed_before_cancellation == 0)
    executions = []
    packages = {
        'installation': ['first', 'second'],
        'preparation': None,
        'after_installation': ['first'],
    }[stage]
    manager = throng(tmp_path, packages=packages, prepare=['first', 'second'])[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def execute(command, **kwargs):
        assert kwargs['token'] is token
        executions.append(command)
        token.cancel()
        return SimpleRunResult(True)

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    error_type = InterruptedInstallationError if stage == 'installation' else PreparationCommandFailedError
    skipped = 'second' if completed_before_cancellation and stage != 'after_installation' else 'first'
    message = (
        f'The installation of package {skipped!r} has been cancelled.'
        if stage == 'installation' else PREPARATION_FAILURE_MESSAGE
    )

    with pytest.raises(error_type, match=match(message)) as caught:
        manager.chain(*commands, token=token, exception=exception)

    first_command = 'first' if stage == 'preparation' else 'pip install first'
    assert executions == ([first_command] if completed_before_cancellation else [])
    cause_type = InterruptedInstallationError if stage == 'installation' else InterruptedChainError
    assert isinstance(caught.value.__cause__, cause_type)
    assert repr(skipped) in str(caught.value.__cause__)
    assert not token
    assert len(created) == 1
    isolate, creation_token = created[0]
    assert creation_token is token
    isolate.kill.assert_called_once_with()
    assert not isolate.lock.locked()
    if builtin_plugin_name == 'directories':
        assert not isolate.path.exists()


@pytest.mark.parametrize('stage', ['installation', 'preparation'])
@pytest.mark.parametrize('exception', [False, True, ValueError, ValueError('custom')])
@pytest.mark.parametrize('commands', [(), ('work', 'more')])
def test_closed_chain_cancellation_after_successful_setup(  # noqa: PLR0913
    tmp_path, monkeypatch, builtin_plugin_name, stage, exception, commands,
):
    """Apply the chain policy when the last successful setup command cancels its token."""
    token = SimpleToken()
    executions = []
    prepare = ['first', 'last'] if stage == 'preparation' else None
    expected_commands = ['pip install package', *(prepare or [])]
    manager = throng(tmp_path, packages=['package'], prepare=prepare)[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def execute(command, **kwargs):
        assert kwargs['token'] is token
        executions.append(command)
        if command == expected_commands[-1]:
            token.cancel()
        return SimpleRunResult(True)

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    error_type = InterruptedChainError if exception is True else ValueError
    expectation = nullcontext() if not commands or exception is False else pytest.raises(error_type)

    with expectation as caught:
        results = manager.chain(*commands, token=token, exception=exception)

    if not commands or exception is False:
        assert [
            (result.success, result.returncode, result.stdout, result.stderr)
            for result in results
        ] == [(False, None, None, None)] * len(commands)
        assert len({id(result) for result in results}) == len(commands)
    elif isinstance(exception, BaseException):
        assert caught.value is exception
    else:
        assert "'work'" in str(caught.value)
    assert executions == expected_commands
    assert not token
    assert len(created) == 1
    isolate, creation_token = created[0]
    assert creation_token is token
    isolate.kill.assert_called_once_with()
    assert not isolate.lock.locked()
    if builtin_plugin_name == 'directories':
        assert not isolate.path.exists()


@pytest.mark.parametrize('setting', ['none', 'installation', 'preparation', 'both'])
@pytest.mark.parametrize('cancelled', [False, True])
@pytest.mark.parametrize('exception', [False, True, ValueError, ValueError('custom')])
def test_empty_closed_chain_still_prepares_and_cleans_up(  # noqa: PLR0913
    tmp_path, monkeypatch, builtin_plugin_name, setting, cancelled, exception,
):
    """Prepare even an empty chain, while a chain without setup ignores cancellation."""
    condition = Mock(return_value=False)
    token = ConditionToken(condition, cancelled=cancelled)
    packages = ['package'] if setting in ('installation', 'both') else None
    prepare = ['setup'] if setting in ('preparation', 'both') else None
    expected_commands = (['pip install package'] if packages else []) + (prepare or [])
    executions = []
    manager = throng(tmp_path, packages=packages, prepare=prepare)[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def execute(command, **kwargs):
        assert kwargs['token'] is token
        executions.append(command)
        return SimpleRunResult(True)

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    setup_cancelled = cancelled and bool(expected_commands)
    error_type = InterruptedInstallationError if packages else PreparationCommandFailedError
    cause_type = InterruptedInstallationError if packages else InterruptedChainError
    message = "The installation of package 'package' has been cancelled." if packages else PREPARATION_FAILURE_MESSAGE
    expectation = pytest.raises(error_type, match=match(message)) if setup_cancelled else nullcontext()

    with expectation as caught:
        results = manager.chain(token=token, exception=exception)

    if setup_cancelled:
        assert isinstance(caught.value.__cause__, cause_type)
        assert executions == []
    else:
        assert results == []
        assert executions == expected_commands
    if not expected_commands:
        condition.assert_not_called()
    assert bool(token) is (not cancelled)
    assert len(created) == 1
    isolate, creation_token = created[0]
    assert creation_token is token
    isolate.kill.assert_called_once_with()
    assert not isolate.lock.locked()
    if builtin_plugin_name == 'directories':
        assert not isolate.path.exists()


@pytest.mark.parametrize('stage', ['installation', 'preparation'])
@pytest.mark.parametrize('cancelled_before_setup', [False, True])
def test_closed_chain_retries_setup_with_a_fresh_token(
    tmp_path, monkeypatch, builtin_plugin_name, stage, cancelled_before_setup,
):
    """Retry unchanged setup on the same manager after cancellation, using a new token."""
    first_token = SimpleToken(cancelled=cancelled_before_setup)
    retry_token = SimpleToken()
    executions = []
    packages = ['package', 'another'] if stage == 'installation' else None
    manager = throng(tmp_path, packages=packages, prepare=['first', 'last'])[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def execute(command, **kwargs):
        executions.append((command, kwargs['token']))
        if kwargs['token'] is first_token:
            first_token.cancel()
        return SimpleRunResult(True)

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    if stage == 'installation':
        error_type = InterruptedInstallationError
        skipped = 'package' if cancelled_before_setup else 'another'
        message = f'The installation of package {skipped!r} has been cancelled.'
    else:
        error_type = PreparationCommandFailedError
        message = PREPARATION_FAILURE_MESSAGE

    with pytest.raises(error_type, match=match(message)):
        manager.chain('work', 'more', token=first_token)

    first_command = 'pip install package' if stage == 'installation' else 'first'
    assert executions == ([] if cancelled_before_setup else [(first_command, first_token)])
    assert len(created) == 1
    created[0][0].kill.assert_called_once_with()
    executions.clear()

    results = manager.chain('work', 'more', token=retry_token)

    assert [result.success for result in results] == [True, True]
    expected_commands = ['pip install package', 'pip install another'] if stage == 'installation' else []
    assert [command for command, _ in executions] == [*expected_commands, 'first', 'last', 'work', 'more']
    assert all(passed is retry_token for _, passed in executions)
    assert not first_token
    assert retry_token
    assert len(created) == 2
    assert created[0][1] is first_token
    assert created[1][1] is retry_token
    assert created[0][0] is not created[1][0]
    for isolate, _ in created:
        isolate.kill.assert_called_once_with()
        assert not isolate.lock.locked()
        if builtin_plugin_name == 'directories':
            assert not isolate.path.exists()


@pytest.mark.parametrize('operation', ['get', 'scope', 'run', 'chain'])
@pytest.mark.parametrize('completed_before_cancellation', [0, 1])
def test_preparation_cancellation_cleans_up_builtin_isolate(
    tmp_path, monkeypatch, builtin_plugin_name, completed_before_cancellation, operation,
):
    """Stop setup under an explicit token and release a real isolate before raising."""
    (tmp_path / 'seed').write_text('original')
    token = SimpleToken(cancelled=completed_before_cancellation == 0)
    module = import_module(f'throng.extensions.{builtin_plugin_name}.isolate')
    executions = []
    allocated = []

    def execute(command, **kwargs):
        assert command == 'first'
        assert kwargs['token'] is token
        executions.append((command, Path(kwargs['directory'])))
        token.cancel()
        return SimpleRunResult(True)

    def allocate():
        directory = TemporaryDirectory()
        allocated.append(directory)
        return directory

    monkeypatch.setattr(module, 'run', execute)
    if builtin_plugin_name == 'directories':
        monkeypatch.setattr(module, 'TemporaryDirectory', allocate)
    manager = throng(tmp_path, prepare=['first', 'second'])[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def invoke():
        if operation == 'get':
            manager.get(manager.read(), token=token)
        elif operation == 'scope':
            with manager.scope(token=token):
                pytest.fail('Cancelled preparation must prevent context entry.')
        else:
            getattr(manager, operation)('must not run', token=token)

    try:
        with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
            invoke()

        assert isinstance(caught.value.__cause__, InterruptedChainError)
        assert len(created) == 1
        isolate, creation_token = created[0]
        assert creation_token is token
        isolate.kill.assert_called_once_with()
        skipped_command = 'first' if completed_before_cancellation == 0 else 'second'
        assert repr(skipped_command) in str(caught.value.__cause__)
        assert [command for command, _ in executions] == (
            ['first'] if completed_before_cancellation else []
        )
        assert (tmp_path / 'seed').read_text() == 'original'
        if builtin_plugin_name == 'local':
            assert not manager.lock.locked()
            assert all(directory == tmp_path for _, directory in executions)
        else:
            assert len(allocated) == 1
            assert not Path(allocated[0].name).exists()
            assert all(directory == Path(allocated[0].name) for _, directory in executions)
    finally:
        for directory in allocated:
            directory.cleanup()


@pytest.mark.parametrize('operation', ['scope', 'run', 'chain'])
@pytest.mark.parametrize('stage', ['installation', 'preparation'])
def test_cancellation_during_setup_command_prevents_use(  # noqa: PLR0915
    tmp_path, monkeypatch, builtin_plugin_name, operation, stage,
):
    """Cancel while a setup command is executing and clean up before reporting its failure."""
    token = SimpleToken()
    entered, release = Event(), Event()
    executions = []
    blocked_command = 'pip install first' if stage == 'installation' else 'first'
    interrupted = SimpleRunResult(False, -9)
    packages = ['first', 'second'] if stage == 'installation' else None
    manager = throng(tmp_path, packages=packages, prepare=['first', 'second'])[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def execute(command, **kwargs):
        assert command == blocked_command
        assert kwargs['token'] is token
        executions.append(command)
        entered.set()
        assert release.wait(5)
        assert not kwargs['token']
        return interrupted

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    future = Future()

    def invoke():
        try:
            if operation in ('run', 'chain'):
                getattr(manager, operation)('must not run', token=token)
            else:
                with manager.scope(token=token):
                    pytest.fail('Interrupted setup must prevent context entry.')
        except BaseException as error:  # noqa: BLE001
            future.set_exception(error)
        else:
            future.set_result(None)

    error_type = InterruptedInstallationError if stage == 'installation' else PreparationCommandFailedError
    message = "The installation of package 'first' failed." if stage == 'installation' else PREPARATION_FAILURE_MESSAGE
    # A cleanup deadlock must fail by timeout instead of blocking executor shutdown.
    worker = Thread(target=invoke, daemon=True)
    worker.start()
    try:
        assert entered.wait(5)
        assert not future.done()
        assert created[0][0].lock.locked()
        created[0][0].kill.assert_not_called()
        token.cancel()
        release.set()
        with pytest.raises(error_type, match=match(message)) as caught:
            future.result(timeout=5)
    finally:
        token.cancel()
        release.set()
        worker.join(timeout=5)

    cause_type = CannotInstallDependencyError if stage == 'installation' else NotSuccessfulRunError
    assert isinstance(caught.value.__cause__, cause_type)
    assert caught.value.__cause__.result is interrupted
    assert executions == [blocked_command]
    assert len(created) == 1
    isolate, creation_token = created[0]
    assert creation_token is token
    isolate.kill.assert_called_once_with()
    assert not isolate.lock.locked()
    if builtin_plugin_name == 'directories':
        assert not isolate.path.exists()
        with pytest.raises(DirectoryDoesNotExistError):
            isolate.run('must not run after cleanup')


@pytest.mark.parametrize('stage', ['installation', 'preparation'])
def test_scope_observes_cancellation_after_configuration(
    tmp_path, monkeypatch, builtin_plugin_name, stage,
):
    """Read the live token at entry even when it was active when the scope was configured."""
    token = SimpleToken()
    executions = []
    packages = ['package'] if stage == 'installation' else None
    manager = throng(tmp_path, packages=packages, prepare=['setup'])[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def execute(command, **_kwargs):
        executions.append(command)
        return SimpleRunResult(True)

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    context = manager.scope(token)
    assert created == []
    assert executions == []
    token.cancel()
    error_type = InterruptedInstallationError if stage == 'installation' else PreparationCommandFailedError
    message = "The installation of package 'package' has been cancelled." if stage == 'installation' else PREPARATION_FAILURE_MESSAGE

    with pytest.raises(error_type, match=match(message)), context:
        pytest.fail('Cancellation before entry must prevent use.')

    assert executions == []
    assert len(created) == 1
    isolate, creation_token = created[0]
    assert creation_token is token
    assert context.isolate is None
    isolate.kill.assert_called_once_with()
    assert not isolate.lock.locked()
    if builtin_plugin_name == 'directories':
        assert not isolate.path.exists()


@pytest.mark.parametrize('default_form', ['bare', 'called'])
def test_configured_scopes_keep_tokens_independent(
    tmp_path, monkeypatch, builtin_plugin_name, default_form,
):
    """Cancel one scope without affecting another scope or a later default scope."""
    executions = []
    first_token, second_token = SimpleToken(), SimpleToken()
    manager = throng(tmp_path, prepare=['setup'])[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def execute(command, **kwargs):
        executions.append((command, kwargs['token']))
        return SimpleRunResult(True)

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    first, second = manager.scope(first_token), manager.scope(second_token)
    first_token.cancel()

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)), first:
        pytest.fail('The first scope was cancelled.')
    assert executions == []

    with second:
        assert executions == [('setup', second_token)]
        assert executions[0][1] is second_token
    second_token.cancel()

    fresh = manager.scope if default_form == 'bare' else manager.scope()
    with fresh:
        assert len(executions) == 2
        assert executions[1][0] == 'setup'
        assert isinstance(executions[1][1], DefaultToken)
    assert len(created) == 3
    assert created[0][1] is first_token
    assert created[1][1] is second_token
    assert created[2][1] is executions[1][1]
    for isolate, _ in created:
        isolate.kill.assert_called_once_with()
        assert not isolate.lock.locked()
        if builtin_plugin_name == 'directories':
            assert not isolate.path.exists()


@pytest.mark.parametrize('user_token_kind', ['explicit', 'default'])
def test_scope_token_does_not_override_user_command_token(
    tmp_path, monkeypatch, builtin_plugin_name, user_token_kind,
):
    """Use the scope token for setup and an independent token for commands in the body."""
    scope_token, user_token = SimpleToken(), SimpleToken()
    executions = []
    manager = throng(tmp_path, packages=['package'], prepare=['setup'])[builtin_plugin_name]
    created = record_created_isolates(monkeypatch, manager)

    def execute(command, **kwargs):
        executions.append((command, kwargs['token']))
        return SimpleRunResult(bool(kwargs['token']))

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    with manager.scope(token=scope_token) as isolate:
        assert [command for command, _ in executions] == ['pip install package', 'setup']
        assert all(passed is scope_token for _, passed in executions)
        scope_token.cancel()
        options = {'token': user_token} if user_token_kind == 'explicit' else {}
        assert isolate.run('work', **options).success
        assert executions[-1][0] == 'work'
        if user_token_kind == 'explicit':
            assert executions[-1][1] is user_token
        else:
            assert isinstance(executions[-1][1], DefaultToken)

    assert len(created) == 1
    assert created[0][1] is scope_token
    isolate.kill.assert_called_once_with()
    assert not isolate.lock.locked()
    if builtin_plugin_name == 'directories':
        assert not isolate.path.exists()


@pytest.mark.parametrize('blocked_command', ['first', 'last'])
def test_get_waits_for_prepare_completion(
    tmp_path, monkeypatch, builtin_plugin_name, blocked_command,
):
    """Keep get blocked until the first and last preparation commands have finished."""
    entered, release = Event(), Event()
    calls = []

    def execute(command, **_kwargs):
        if command == blocked_command:
            entered.set()
            assert release.wait(5)
        calls.append(command)
        return SimpleRunResult(True)

    monkeypatch.setattr(f'throng.extensions.{builtin_plugin_name}.isolate.run', execute)
    manager = throng(tmp_path, prepare=['first', 'last'])[builtin_plugin_name]
    state = manager.read()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(manager.get, state)
        try:
            assert entered.wait(5)
            assert not future.done()
        finally:
            release.set()
            isolate = future.result(timeout=5)
        try:
            assert calls == ['first', 'last']
        finally:
            isolate.kill()


def test_prepare_uses_supplied_snapshot(tmp_path, builtin_plugin_name):
    """Prepare restored snapshot contents while the local plugin uses current files."""
    (tmp_path / 'seed').write_text('saved')
    prepare = [
        run_python_command(
            "from pathlib import Path; Path('prepared').write_text(Path('seed').read_text())",
        ),
    ]
    manager = throng(tmp_path, prepare=prepare)[builtin_plugin_name]
    state = manager.read()
    (tmp_path / 'seed').write_text('new')
    isolate = manager.get(state)
    try:
        assert (isolate.path / 'prepared').read_text() == (
            'new' if builtin_plugin_name == 'local' else 'saved'
        )
    finally:
        isolate.kill()


@pytest.mark.parametrize('failure', ['nonzero_exit', 'missing_executable'])
@pytest.mark.parametrize('operation', ['get', 'scope', 'run', 'chain'])
def test_failed_prepare_prevents_use(tmp_path, builtin_plugin_name, failure, operation, recorded_executions):
    """Stop at failed preparation and retain its result without executing later commands."""
    failed = (
        run_python_command('raise SystemExit(17)')
        if failure == 'nonzero_exit'
        else 'throng_nonexistent_prepare_command_6d5e16cc'
    )
    after = run_python_command(
        "from pathlib import Path; Path('continued').write_text('yes')",
    )
    manager = throng(tmp_path, prepare=[failed, after])[builtin_plugin_name]
    expectation = pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE))
    if operation == 'get':
        with expectation as caught:
            manager.get(manager.read())
    elif operation == 'scope':
        with expectation as caught, manager.scope:
            pytest.fail('A failed preparation must prevent context entry.')
    else:
        with expectation as caught:
            getattr(manager, operation)('must not execute')
    assert [call[0] for call in recorded_executions] == [failed]
    assert recorded_executions[0][2].success is False
    if failure == 'nonzero_exit':
        assert recorded_executions[0][2].returncode == 17
    cause = caught.value.__cause__
    assert isinstance(cause, NotSuccessfulRunError)
    assert cause.result is recorded_executions[0][2]
    assert caught.value.__suppress_context__ is True
    assert not (recorded_executions[0][1] / 'continued').exists()


@pytest.mark.parametrize('operation', ['get', 'scope', 'run', 'chain'])
@pytest.mark.parametrize(
    'failure',
    [
        'nonzero_exit',
        'missing_executable',
        'empty_command',
        'unclosed_quote',
        'exception',
        'keyboard_interrupt',
        'system_exit',
    ],
)
def test_failed_prepare_removes_directory_before_propagating(
    tmp_path, monkeypatch, operation, failure,
):
    """Remove allocated resources even while the caller retains the failure traceback."""
    commands = {
        'nonzero_exit': run_python_command('raise SystemExit(17)'),
        'missing_executable': 'throng_nonexistent_prepare_command_6d5e16cc',
        'empty_command': '',
        'unclosed_quote': 'python "',
    }
    interruption = {
        'exception': RuntimeError('executor failed'),
        'keyboard_interrupt': KeyboardInterrupt(),
        'system_exit': SystemExit(1),
    }.get(failure)
    module = import_module('throng.extensions.directories.isolate')
    original_run = module.run
    execution_directories = []

    def execute(command, **kwargs):
        execution_directories.append(Path(kwargs['directory']))
        if interruption is not None:
            raise interruption
        return original_run(command, **kwargs)

    monkeypatch.setattr(module, 'run', execute)
    manager = directories(tmp_path, prepare=[commands.get(failure, 'prepare')])
    expected_type = (
        type(interruption)
        if failure in ('keyboard_interrupt', 'system_exit')
        else PreparationCommandFailedError
    )
    try:
        expectation = pytest.raises(
            expected_type,
            match=match(PREPARATION_FAILURE_MESSAGE) if expected_type is PreparationCommandFailedError else None,
        )
        if operation == 'get':
            with expectation as caught:
                manager.get(manager.read())
        elif operation == 'scope':
            with expectation as caught, manager.scope:
                pytest.fail('A failed preparation must prevent context entry.')
        else:
            with expectation as caught:
                getattr(manager, operation)('must not execute')
        assert caught.value.__traceback__ is not None
        if interruption is not None:
            if failure == 'exception':
                assert caught.value.__cause__ is interruption
            else:
                assert caught.value is interruption
        assert len(execution_directories) == 1
        assert not execution_directories[0].exists(), (
            'Cleanup must happen before the caller receives the error.'
        )
    finally:
        for directory in execution_directories:
            if directory.exists():
                rmtree(directory)
