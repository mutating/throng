import re
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from shlex import join as shell_join
from threading import Barrier, Event
from types import MethodType
from unittest.mock import MagicMock, Mock, call

import pytest
from cantok import ConditionToken, DefaultToken, SimpleToken
from full_match import match

from throng.abstracts.abstract_isolate import AbstractIsolate
from throng.abstracts.abstract_manager import AbstractManager, ContextIsolateManager
from throng.abstracts.results import SimpleRunResult
from throng.errors import (
    ArgumentsRedefinitionError,
    CannotCancelNonExistingIsolateError,
    CannotInstallDependencyError,
    CannotKillAgainError,
    InfrastructureError,
    InterruptedChainError,
    InterruptedInstallationError,
    IsolatePoolKilledError,
    NotSuccessfulRunError,
    NotSupportedCommandError,
    PreparationCommandFailedError,
)
from throng.extensions.directories.isolate import DirectoriesIsolate
from throng.extensions.directories.manager import DirectoriesManager
from throng.extensions.local.manager import LocalManager

INSTALLATION_FAILURE_MESSAGE = 'Failed to install packages in the isolate.'
PREPARATION_FAILURE_MESSAGE = 'Failed to execute the isolate preparation commands.'
POOL_SUBMISSION_REJECTED_MESSAGE = 'Cannot submit commands after isolate pool shutdown has started.'
POOL_SHUTDOWN_ALREADY_REQUESTED_MESSAGE = 'Shutdown has already been requested for this isolate pool.'


@pytest.mark.parametrize('form', ['omitted', 'none', 'empty'])
def test_absent_preparation_does_not_execute_or_destroy(form):
    """Keep an isolate alive without running commands when no preparation is needed."""
    isolate = Mock(spec=AbstractIsolate)
    options = {'omitted': {}, 'none': {'prepare': None}, 'empty': {'prepare': []}}

    manager = Mock(spec=AbstractManager)
    AbstractManager.__init__(manager, '.', **options[form])
    manager._get.return_value = isolate

    assert AbstractManager.get(manager, b'snapshot') is isolate
    token = manager._get.call_args.kwargs['token']
    assert isinstance(token, DefaultToken)
    manager._get.assert_called_once_with(b'snapshot', token=token)

    assert isolate.mock_calls == []
    assert options['empty']['prepare'] == []


@pytest.mark.parametrize('prepare', [None, []])
def test_get_passes_explicit_token_to_creation_without_preparation(prepare):
    """Pass the caller's token to the creation hook even when there are no commands."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=prepare)
    manager._get.return_value = isolate
    token = SimpleToken()

    assert AbstractManager.get(manager, b'snapshot', token=token) is isolate

    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert manager._get.call_args.kwargs['token'] is token
    assert isolate.mock_calls == []


def test_get_installs_packages_before_preparation_with_the_same_token():
    """Install all requested packages before running setup in the new isolate."""
    packages = ['first-package', 'second-package']
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=packages, prepare=['setup'])
    manager._get.return_value = isolate
    token = SimpleToken()

    assert AbstractManager.get(manager, b'snapshot', token=token) is isolate

    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert isolate.mock_calls == [
        call.install('first-package', 'second-package', token=token),
        call.chain('setup', exception=True, token=token),
    ]
    assert packages == ['first-package', 'second-package']
    isolate.kill.assert_not_called()


@pytest.mark.parametrize('prepare', [None, []])
def test_get_installs_packages_without_preparation(prepare):
    """Install requested packages even when there are no setup commands."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=['package'], prepare=prepare)
    manager._get.return_value = isolate
    token = SimpleToken()

    assert AbstractManager.get(manager, b'snapshot', token=token) is isolate

    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert isolate.mock_calls == [call.install('package', token=token)]


@pytest.mark.parametrize('packages', [None, []])
def test_get_skips_installation_without_packages(packages):
    """Skip installation for absent and explicitly empty package settings."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=packages, prepare=['setup'])
    manager._get.return_value = isolate
    token = SimpleToken()

    assert AbstractManager.get(manager, b'snapshot', token=token) is isolate

    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert isolate.mock_calls == [call.chain('setup', exception=True, token=token)]


@pytest.mark.parametrize('message', ['installation failed', ''])
@pytest.mark.parametrize(
    'error_type',
    [
        CannotInstallDependencyError,
        RuntimeError,
        OSError,
        KeyboardInterrupt,
        SystemExit,
        GeneratorExit,
        BaseException,
    ],
)
def test_get_failed_installation_cleans_up_before_preparation(error_type, message):
    """Destroy the isolate on install failure while retaining the original cause."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=['first', 'second'], prepare=['never'])
    manager._get.return_value = isolate
    original = error_type(message)
    isolate.install.side_effect = original
    token = SimpleToken()
    expected_type = InterruptedInstallationError if issubclass(error_type, Exception) else error_type
    expected_message = INSTALLATION_FAILURE_MESSAGE if isinstance(original, Exception) and not message else message

    with pytest.raises(expected_type, match=match(expected_message)) as caught:
        AbstractManager.get(manager, b'snapshot', token=token)

    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert isolate.mock_calls == [call.install('first', 'second', token=token), call.kill()]
    if isinstance(original, Exception):
        assert caught.value.__cause__ is original
    else:
        assert caught.value is original


@pytest.mark.parametrize('error_type', [CannotInstallDependencyError, KeyboardInterrupt])
def test_installation_cleanup_error_preserves_original_context(error_type):
    """Expose failed cleanup while retaining the installation error as context."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=['package'], prepare=['never'])
    manager._get.return_value = isolate
    original = error_type('installation failed')
    cleanup_error = OSError('cleanup failed')
    isolate.install.side_effect = original
    isolate.kill.side_effect = cleanup_error
    token = SimpleToken()

    with pytest.raises(OSError, match='cleanup failed') as caught:
        AbstractManager.get(manager, b'snapshot', token=token)

    assert caught.value is cleanup_error
    assert caught.value.__context__ is original
    assert isolate.mock_calls == [call.install('package', token=token), call.kill()]


def test_get_shares_explicit_token_between_creation_and_preparation():
    """Use the same caller-owned token for creation and every ordered setup command."""
    commands = ['first', 'second', 'first', 'third']
    expected_commands = commands.copy()
    events = []
    token = SimpleToken()
    isolate = Mock(spec=AbstractIsolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=commands)

    def create(state, token):
        events.append(('create', state, token))
        return isolate

    def execute(command, token):
        events.append(('prepare', command, token))
        return SimpleRunResult(True)

    manager._get.side_effect = create
    isolate._run.side_effect = execute

    assert AbstractManager.get(manager, b'snapshot', token=token) is isolate

    assert events == [('create', b'snapshot', token)] + [
        ('prepare', command, token) for command in expected_commands
    ]
    assert all(passed_token is token for _, _, passed_token in events)
    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert isolate.mock_calls == [call._run(command, token=token) for command in expected_commands]
    assert commands == expected_commands
    isolate.kill.assert_not_called()


@pytest.mark.parametrize('completed_before_cancellation', [0, 1])
def test_get_cancellation_during_preparation_stops_and_cleans_up(completed_before_cancellation):
    """Skip remaining setup commands and destroy the isolate when its token expires."""
    token = SimpleToken(cancelled=completed_before_cancellation == 0)
    isolate = Mock(spec=AbstractIsolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=['first', 'second'])
    manager._get.return_value = isolate

    def execute(command, **kwargs):
        assert command == 'first'
        assert kwargs['token'] is token
        token.cancel()
        return SimpleRunResult(True)

    isolate._run.side_effect = execute

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
        AbstractManager.get(manager, b'snapshot', token=token)

    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert isinstance(caught.value.__cause__, InterruptedChainError)
    skipped_command = 'first' if completed_before_cancellation == 0 else 'second'
    assert repr(skipped_command) in str(caught.value.__cause__)
    expected_calls = [call._run('first', token=token)] if completed_before_cancellation else []
    assert isolate.mock_calls == [*expected_calls, call.kill()]
    isolate.kill.assert_called_once_with()


def test_get_skips_preparation_when_creation_hook_cancels_token():
    """Honor cancellation triggered inside _get before the first setup command."""
    token = SimpleToken()
    isolate = Mock(spec=AbstractIsolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=['first', 'second'])

    def create(state, **kwargs):
        assert state == b'snapshot'
        assert kwargs['token'] is token
        token.cancel()
        return isolate

    manager._get.side_effect = create

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
        AbstractManager.get(manager, b'snapshot', token=token)

    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert isinstance(caught.value.__cause__, InterruptedChainError)
    assert "'first'" in str(caught.value.__cause__)
    assert isolate.mock_calls == [call.kill()]
    isolate.kill.assert_called_once_with()


def test_failed_preparation_keeps_explicit_token_and_result_through_cleanup():
    """Keep the caller's token on a failed command while preserving its result."""
    token = SimpleToken()
    failed = SimpleRunResult(False, 17, 'output', 'diagnostic')
    isolate = Mock(spec=AbstractIsolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    isolate._run.return_value = failed
    manager = Mock(spec=AbstractManager, packages=None, prepare=['bad', 'unreachable'])
    manager._get.return_value = isolate

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
        AbstractManager.get(manager, b'snapshot', token=token)

    manager._get.assert_called_once_with(b'snapshot', token=token)
    assert manager._get.call_args.kwargs['token'] is token
    assert isolate.mock_calls == [call._run('bad', token=token), call.kill()]
    assert isolate._run.call_args.kwargs['token'] is token
    assert isinstance(caught.value.__cause__, NotSuccessfulRunError)
    assert caught.value.__cause__.result is failed


@pytest.mark.parametrize(
    'commands',
    [['one'], ['first', 'second', 'first'], ['', ' ', 'Привет', 'a\nb', '"a b"; x']],
)
@pytest.mark.parametrize('returncode', [0, 7, None])
def test_successful_preparation_preserves_commands_and_keeps_isolate_alive(commands, returncode):
    """Execute unchanged commands in order and trust success rather than exit codes."""
    original_commands = commands.copy()
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=commands)
    manager._get.return_value = isolate
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    results = [SimpleRunResult(True, returncode, command, 'diagnostic') for command in commands]
    isolate._run.side_effect = results

    assert AbstractManager.get(manager, b'snapshot') is isolate

    token = isolate._run.call_args.kwargs['token']
    assert isinstance(token, DefaultToken)
    assert isolate.mock_calls == [call._run(command, token=token) for command in original_commands]
    assert commands == original_commands
    assert [(result.success, result.returncode, result.stdout, result.stderr) for result in results] == [
        (True, returncode, command, 'diagnostic') for command in original_commands
    ]


@pytest.mark.parametrize('blocked_command', ['first', 'last'])
def test_get_waits_until_preparation_has_finished(blocked_command):
    """Keep get blocked until every preparation command has returned."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=['first', 'last'])
    manager._get.return_value = isolate
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    entered, release = Event(), Event()

    def execute(command, **_kwargs):
        if command == blocked_command:
            entered.set()
            assert release.wait(5)
        return SimpleRunResult(True)

    isolate._run.side_effect = execute
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(AbstractManager.get, manager, b'snapshot')
        try:
            assert entered.wait(5)
            assert not future.done()
        finally:
            release.set()
        assert future.result(timeout=5) is isolate

    assert [entry.args[0] for entry in isolate._run.call_args_list] == ['first', 'last']
    isolate.kill.assert_not_called()


@pytest.mark.parametrize('failed_at', [0, 1, 2, 'all'])
@pytest.mark.parametrize('returncode', [0, 1, -9, None])
def test_unsuccessful_preparation_stops_chain_then_cleans_up(failed_at, returncode):
    """Stop at the first failure, preserve its result and clean up before raising."""
    commands = ['first', 'second', 'third']
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=commands)
    manager._get.return_value = isolate
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    results = [
        SimpleRunResult(failed_at not in (index, 'all'), returncode, f'out-{index}', f'err-{index}')
        for index in range(3)
    ]
    isolate._run.side_effect = results

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
        AbstractManager.get(manager, b'snapshot')

    token = isolate._run.call_args.kwargs['token']
    assert isinstance(token, DefaultToken)
    first_failure = 0 if failed_at == 'all' else failed_at
    assert isolate.mock_calls == [
        call._run(command, token=token) for command in commands[:first_failure + 1]
    ] + [call.kill()]
    assert commands == ['first', 'second', 'third']
    cause = caught.value.__cause__
    assert isinstance(cause, NotSuccessfulRunError)
    assert cause.result is results[first_failure]
    assert commands[first_failure] in str(cause)
    assert str(cause) == cause.message
    assert caught.value.__suppress_context__ is True
    assert [(result.success, result.returncode, result.stdout, result.stderr) for result in results] == [
        (failed_at not in (index, 'all'), returncode, f'out-{index}', f'err-{index}')
        for index in range(3)
    ]


@pytest.mark.parametrize('success', [False, True])
def test_preparation_uses_success_instead_of_result_truthiness(success):
    """Interpret only the protocol's success flag, never the result object's truthiness."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=['prepare'])
    manager._get.return_value = isolate
    result = MagicMock(success=success, returncode=None)
    result.__bool__.side_effect = AssertionError('Result truthiness must not be inspected.')
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    isolate._run.return_value = result

    if success:
        assert AbstractManager.get(manager, b'snapshot') is isolate
        isolate.kill.assert_not_called()
    else:
        with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
            AbstractManager.get(manager, b'snapshot')
        assert isinstance(caught.value.__cause__, NotSuccessfulRunError)
        assert caught.value.__cause__.result is result
        isolate.kill.assert_called_once_with()
    result.__bool__.assert_not_called()


@pytest.mark.parametrize('position', [0, 1, 2])
@pytest.mark.parametrize('error_type', [RuntimeError, OSError, NotSupportedCommandError])
def test_preparation_exception_stops_execution_and_preserves_cause(position, error_type):
    """Stop on an executor exception, release resources and expose the original cause."""
    commands = ['first', 'second', 'third']
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=commands)
    manager._get.return_value = isolate
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    original = error_type('execution failed')
    isolate._run.side_effect = [SimpleRunResult(True)] * position + [original]

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
        AbstractManager.get(manager, b'snapshot')

    token = isolate._run.call_args.kwargs['token']
    assert isolate.mock_calls == [
        call._run(command, token=token) for command in commands[:position + 1]
    ] + [call.kill()]
    assert caught.value.__cause__ is original
    assert caught.value.__suppress_context__ is True
    assert caught.value.__cause__.args == ('execution failed',)
    assert commands == ['first', 'second', 'third']


@pytest.mark.parametrize('position', [0, 1, 2])
@pytest.mark.parametrize('error_type', [KeyboardInterrupt, SystemExit, GeneratorExit, BaseException])
def test_preparation_interruption_cleans_up_and_keeps_original_exception(position, error_type):
    """Preserve process-control exceptions by identity after releasing resources."""
    commands = ['first', 'second', 'third']
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=commands)
    manager._get.return_value = isolate
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    original = error_type('interrupted')
    isolate._run.side_effect = [SimpleRunResult(True)] * position + [original]

    with pytest.raises(error_type) as caught:
        AbstractManager.get(manager, b'snapshot')

    token = isolate._run.call_args.kwargs['token']
    assert isolate.mock_calls == [
        call._run(command, token=token) for command in commands[:position + 1]
    ] + [call.kill()]
    assert caught.value is original
    assert caught.value.args == ('interrupted',)
    assert caught.value.__cause__ is None


def test_custom_chain_failure_preserves_result_without_reexecuting_commands():
    """Request exceptions from custom chains and preserve their failed result unchanged."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=['same', 'same'])
    manager._get.return_value = isolate
    result = Mock(success=False, extra=object())
    original = NotSuccessfulRunError('plugin failed', result)
    isolate.chain.side_effect = original

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
        AbstractManager.get(manager, b'snapshot')

    assert caught.value.__cause__ is original
    assert caught.value.__cause__.result is result
    token = isolate.chain.call_args.kwargs['token']
    assert isinstance(token, DefaultToken)
    assert isolate.mock_calls == [call.chain('same', 'same', exception=True, token=token), call.kill()]


def test_custom_chain_exception_is_wrapped_with_its_original_diagnostics():
    """Keep a plugin-specific preparation error as the cause instead of discarding it."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=['prepare'])
    manager._get.return_value = isolate
    result = SimpleRunResult(False, 9, '', 'plugin diagnostic')
    original = PreparationCommandFailedError('plugin failed')
    original.__cause__ = NotSuccessfulRunError('executor failed', result)
    isolate.chain.side_effect = original

    with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
        AbstractManager.get(manager, b'snapshot')

    assert caught.value is not original
    assert caught.value.__cause__ is original
    assert original.__cause__.result is result
    assert str(original) == 'plugin failed'
    token = isolate.chain.call_args.kwargs['token']
    assert isinstance(token, DefaultToken)
    assert isolate.mock_calls == [call.chain('prepare', exception=True, token=token), call.kill()]


@pytest.mark.parametrize('failure', ['result', 'exception'])
def test_cleanup_errors_are_not_swallowed(failure):
    """Expose cleanup failure and retain the execution exception as its context."""
    isolate = Mock(spec=AbstractIsolate)
    manager = Mock(spec=AbstractManager, packages=None, prepare=['prepare'])
    manager._get.return_value = isolate
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    original = RuntimeError('execution failed') if failure == 'exception' else None
    isolate._run.side_effect = original
    isolate._run.return_value = SimpleRunResult(False)
    cleanup_error = OSError('cleanup failed')
    isolate.kill.side_effect = cleanup_error

    with pytest.raises(OSError, match='cleanup failed') as caught:
        AbstractManager.get(manager, b'snapshot')

    assert caught.value is cleanup_error
    if failure == 'exception':
        assert caught.value.__context__ is original
    else:
        assert isinstance(caught.value.__context__, NotSuccessfulRunError)
        assert caught.value.__context__.result is isolate._run.return_value
    isolate._run.assert_called_once()
    isolate.kill.assert_called_once_with()


@pytest.mark.parametrize('failure', ['result', 'exception'])
def test_preparation_failures_do_not_share_diagnostics_with_other_isolates(failure):
    """Keep failure causes independent and allow the same manager to prepare a fresh isolate."""
    errors = []
    manager = Mock(spec=AbstractManager, packages=None, prepare=['prepare'])
    for _ in range(2):
        isolate = Mock(spec=AbstractIsolate)
        manager._get.return_value = isolate
        isolate.chain = MethodType(AbstractIsolate.chain, isolate)
        isolate.run = MethodType(AbstractIsolate.run, isolate)
        isolate._run.return_value = SimpleRunResult(False)
        if failure == 'exception':
            isolate._run.side_effect = RuntimeError('execution failed')
        with pytest.raises(PreparationCommandFailedError, match=match(PREPARATION_FAILURE_MESSAGE)) as caught:
            AbstractManager.get(manager, b'snapshot')
        errors.append(caught.value)

    assert errors[0] is not errors[1]
    assert errors[0].__cause__ is not errors[1].__cause__
    if failure == 'result':
        assert isinstance(errors[0].__cause__, NotSuccessfulRunError)
        assert isinstance(errors[1].__cause__, NotSuccessfulRunError)
        errors[0].__cause__.result.stdout = 'annotated'
        assert errors[1].__cause__.result.stdout is None
    else:
        errors[0].__cause__.args = ('annotated',)
        assert errors[1].__cause__.args == ('execution failed',)
    fresh = Mock(spec=AbstractIsolate)
    fresh.chain = MethodType(AbstractIsolate.chain, fresh)
    fresh.run = MethodType(AbstractIsolate.run, fresh)
    fresh._run.return_value = SimpleRunResult(True)

    manager._get.return_value = fresh

    assert AbstractManager.get(manager, b'snapshot') is fresh

    fresh._run.assert_called_once()
    fresh.kill.assert_not_called()


@pytest.mark.parametrize('path_kind', ['string', 'path', 'absolute'])
@pytest.mark.parametrize('name', ['.', 'missing', 'space here/каталог'])
@pytest.mark.parametrize('exclude', [None, [], ['cache/', '*.tmp', '!keep.tmp']])
def test_initialization_is_lazy(tmp_path, monkeypatch, path_kind, name, exclude):
    """Store source settings without reading or creating the source directory."""
    monkeypatch.chdir(tmp_path)
    path = {'string': name, 'path': Path(name), 'absolute': tmp_path / name}[path_kind]
    expected_exclude = None if exclude is None else exclude.copy()

    manager = DirectoriesManager(path, exclude)

    assert manager.path == Path(path)
    assert manager.exclude == expected_exclude
    assert list(tmp_path.iterdir()) == []


def test_default_exclusions_are_absent():
    """Leave file exclusions unset when callers omit them."""
    assert DirectoriesManager('.').exclude is None


@pytest.mark.parametrize('as_string', [False, True])
@pytest.mark.parametrize('prepare', [None, [], ['first', 'second', 'first']])
def test_initialization_stores_preparation_without_executing(as_string, prepare):
    """Store preparation independently of path normalization, without doing any work."""
    manager = Mock(spec=AbstractManager)
    path = Path('not created') / 'каталог'
    expected = None if prepare is None else prepare.copy()

    AbstractManager.__init__(manager, str(path) if as_string else path, prepare=prepare)

    assert manager.path == path
    assert manager.exclude is None
    assert manager.prepare == expected
    assert prepare == expected
    assert manager.mock_calls == []


def test_default_preparation_is_absent():
    """Keep preparation optional for managers that inherit the base constructor."""
    manager = Mock(spec=AbstractManager)

    AbstractManager.__init__(manager, '.')

    assert manager.prepare is None
    assert manager.mock_calls == []


@pytest.mark.parametrize(
    ('manager_type', 'name'),
    [
        (LocalManager, 'LocalManager'),
        (DirectoriesManager, 'DirectoriesManager'),
    ],
)
@pytest.mark.parametrize(
    ('path', 'exclude', 'expected'),
    [
        ('.', None, "('.')"),
        ('.', [], "('.', exclude=[])"),
        (
            'каталог',
            ['*.tmp'],
            "('каталог', exclude=['*.tmp'])",
        ),
    ],
)
def test_representation_includes_explicit_settings(
    manager_type,
    name,
    path,
    exclude,
    expected,
):
    """Show the concrete manager, source path and explicitly supplied exclusions."""
    assert repr(manager_type(path, exclude)) == name + expected


@pytest.mark.parametrize('implemented', [(), ('read',), ('_get',), ('read', '_get')])
def test_manager_requires_read_and_creation_hook(implemented):
    """Reject incomplete plugins while allowing managers implementing both operations."""
    manager_type = type(
        'Manager',
        (AbstractManager,),
        {name: Mock() for name in implemented},
    )

    if len(implemented) == 2:
        assert isinstance(manager_type('.'), AbstractManager)
    else:
        with pytest.raises(TypeError, match='abstract'):
            manager_type('.')


@pytest.mark.parametrize('prepare', [None, [], ['prepare']])
def test_scope_is_lazy_and_independent(monkeypatch, prepare):
    """Allocate a fresh context on demand without creating an isolate early."""
    manager = DirectoriesManager('.', prepare=prepare)
    read, get = Mock(), Mock()
    monkeypatch.setattr(manager, 'read', read)
    monkeypatch.setattr(manager, 'get', get)

    first, second = manager.scope, manager.scope

    assert first is not second
    assert first.manager is second.manager is manager
    assert first.isolate is second.isolate is None
    read.assert_not_called()
    get.assert_not_called()


@pytest.mark.parametrize('form', ['default', 'positional', 'keyword'])
@pytest.mark.parametrize('cancelled', [False, True])
def test_configured_scope_is_lazy_and_passes_token(monkeypatch, form, cancelled):
    manager = LocalManager('.', None)
    events = Mock()
    events.read.return_value = b'snapshot'
    monkeypatch.setattr(manager, 'read', events.read)
    monkeypatch.setattr(manager, 'get', events.get)
    condition = Mock(return_value=False)
    token = ConditionToken(condition, cancelled=cancelled)
    context = manager.scope
    if form == 'default':
        configured = context()
    elif form == 'positional':
        configured = context(token)
    else:
        configured = context(token=token)

    assert configured is context
    assert events.mock_calls == []
    condition.assert_not_called()
    with context as isolate:
        passed_token = events.get.call_args.kwargs['token']
        if form == 'default':
            assert isinstance(passed_token, DefaultToken)
        else:
            assert passed_token is token
        assert events.mock_calls == [call.read(), call.get(b'snapshot', token=passed_token)]
        assert isolate is events.get.return_value
    isolate.kill.assert_called_once_with()


@pytest.mark.parametrize(
    ('first_form', 'second_form', 'cancelled', 'state'),
    [
        ('default', 'other', False, None),
        ('explicit', 'default', False, None),
        ('explicit', 'default', True, None),
        ('default', 'default', False, None),
        ('explicit', 'same', False, None),
        ('explicit', 'same', True, None),
        ('explicit', 'other', False, None),
        ('explicit', 'other', True, None),
        pytest.param('explicit', 'other', False, b'', id='empty-snapshot'),
        pytest.param('explicit', 'other', False, b'\x00\xff', id='opaque-snapshot'),
    ],
)
def test_scope_rejects_token_redefinition(monkeypatch, tmp_path, first_form, second_form, cancelled, state):  # noqa: PLR0913
    """Keep the first token and snapshot when a configured scope rejects new arguments."""
    manager = LocalManager(tmp_path, None)
    read, get = manager.read, manager.get
    operations = []

    def read_state():
        snapshot = read()
        operations.append(('read', snapshot))
        return snapshot

    def open_isolate(snapshot, **options):
        operations.append(('get', snapshot, options['token']))
        return get(snapshot, **options)

    monkeypatch.setattr(manager, 'read', read_state)
    monkeypatch.setattr(manager, 'get', open_isolate)
    token = SimpleToken(cancelled=cancelled)
    context = manager.scope
    if first_form == 'default':
        context()
        original_token = context.token
        assert isinstance(original_token, DefaultToken)
    else:
        context(token, state)
        original_token = token

    if second_form == 'default':
        options = {}
    elif second_form == 'same':
        options = {'token': token}
    else:
        options = {'token': SimpleToken()}
    if state is not None:
        options['state'] = b'changed'

    with pytest.raises(ArgumentsRedefinitionError, match=match('The token or the state were already defined earlier.')):
        context(**options)

    assert operations == []
    with context as isolate:
        assert isolate.path == tmp_path
    expected = [('read', b''), ('get', b'', original_token)] if state is None else [('get', state, original_token)]
    assert operations == expected
    assert operations[-1][2] is original_token


@pytest.mark.parametrize('operation', ['scope', 'run', 'chain'])
@pytest.mark.parametrize('failure', ['preparation', 'interrupt', 'exit'])
def test_failed_preparation_never_exposes_an_isolate(monkeypatch, operation, failure):
    """Propagate creation failures unchanged and leave cleanup to get."""
    manager = DirectoriesManager('.', prepare=['setup'])
    result = SimpleRunResult(False, 1, '', 'setup failed')
    cause = NotSuccessfulRunError('setup failed', result)
    error = {
        'preparation': PreparationCommandFailedError('setup failed'),
        'interrupt': KeyboardInterrupt(),
        'exit': SystemExit(2),
    }[failure]
    if failure == 'preparation':
        error.__cause__ = cause
    events = Mock()
    events.read.return_value = b'snapshot'
    events.get.side_effect = error
    monkeypatch.setattr(manager, 'read', events.read)
    monkeypatch.setattr(manager, 'get', events.get)
    context = manager.scope
    expectation = pytest.raises(type(error))

    if operation == 'scope':
        with expectation as caught, context:
            pytest.fail('Failed preparation must prevent entry.')
        assert context.isolate is None
    else:
        with expectation as caught:
            getattr(manager, operation)('must not run')

    assert caught.value is error
    creation_options = {'token': events.get.call_args.kwargs['token']} if operation != 'scope' else {}
    assert events.mock_calls == [call.read(), call.get(b'snapshot', **creation_options)]
    events.get.return_value.run.assert_not_called()
    events.get.return_value.chain.assert_not_called()
    events.get.return_value.kill.assert_not_called()
    if failure == 'preparation':
        assert caught.value.__cause__ is cause
        assert caught.value.__cause__.result is result


@pytest.mark.parametrize('state', [b'', b'snapshot', b'\x00\xff'])
def test_context_passes_opaque_state(state):
    """Create the isolate from the exact snapshot returned by the manager."""
    manager = Mock()
    manager.read.return_value = state
    context = ContextIsolateManager(manager)

    isolate = context.__enter__()

    assert manager.mock_calls == [call.read(), call.get(state)]
    assert isolate is context.isolate is manager.get.return_value
    context.__exit__(None, None, None)
    isolate.kill.assert_called_once_with()


@pytest.mark.parametrize('stage', ['read', 'get'])
def test_failed_context_entry_preserves_error(stage):
    """Stop construction immediately when reading or creating an isolate fails."""
    manager = Mock()
    error = OSError('creation failed')
    getattr(manager, stage).side_effect = error
    context = ContextIsolateManager(manager)

    with pytest.raises(OSError, match='creation failed') as caught, context:
        pytest.fail('The context body must not be entered.')

    assert caught.value is error
    assert context.isolate is None
    assert manager.mock_calls == [call.read()] + (
        [call.get(manager.read.return_value)] if stage == 'get' else []
    )


@pytest.mark.parametrize(
    'error_type',
    [None, ValueError, KeyboardInterrupt, SystemExit],
)
@pytest.mark.parametrize('truthy_isolate', [False, True])
@pytest.mark.parametrize('token_kind', ['omitted', 'active', 'cancelled'])
def test_context_cleans_up_on_every_exit(error_type, truthy_isolate, token_kind):
    """Clean up even a false-valued isolate without suppressing body exceptions."""
    manager = Mock()
    isolate = MagicMock()
    isolate.__bool__.return_value = truthy_isolate
    manager.get.return_value = isolate
    error = error_type('body failed') if error_type else None
    token = SimpleToken(cancelled=token_kind == 'cancelled')
    context = ContextIsolateManager(manager)
    if token_kind != 'omitted':
        context(token)

    expectation = pytest.raises(error_type) if error_type else nullcontext()
    with expectation as caught, context as actual:
        assert actual is isolate
        if error is not None:
            raise error

    if error is not None:
        assert caught.value is error
    isolate.kill.assert_called_once_with()
    assert bool(token) is (token_kind != 'cancelled')


@pytest.mark.parametrize('failed_stage', [None, 'read', 'get'])
def test_exit_without_isolate_is_rejected(failed_stage):
    """Explain why a context without a successfully created isolate cannot close."""
    manager = Mock()
    context = ContextIsolateManager(manager)
    if failed_stage:
        getattr(manager, failed_stage).side_effect = OSError('entry failed')
        with pytest.raises(OSError, match='entry failed'):
            context.__enter__()

    with pytest.raises(CannotCancelNonExistingIsolateError, match="haven't entered"):
        context.__exit__(None, None, None)

    manager.get.return_value.kill.assert_not_called()


@pytest.mark.parametrize('nested', [False, True])
def test_contexts_manage_separate_isolates(monkeypatch, nested):
    """Keep separate scopes independent and close nested isolates in reverse order."""
    manager = DirectoriesManager('.')
    events = Mock()
    first, second = Mock(), Mock()
    events.attach_mock(first, 'first')
    events.attach_mock(second, 'second')
    read = Mock(side_effect=[b'first', b'second'])
    get = Mock(side_effect=[first, second])
    monkeypatch.setattr(manager, 'read', read)
    monkeypatch.setattr(manager, 'get', get)

    with manager.scope as outer:
        assert outer is first
        if nested:
            with manager.scope as inner:
                assert inner is second
            first.kill.assert_not_called()
    if not nested:
        with manager.scope as later:
            assert later is second

    assert read.call_count == 2
    assert get.call_args_list == [call(b'first'), call(b'second')]
    assert events.mock_calls == (
        [call.second.kill(), call.first.kill()]
        if nested
        else [call.first.kill(), call.second.kill()]
    )


@pytest.mark.parametrize(
    ('method', 'commands'),
    [
        ('run', ('',)),
        ('run', (' \t世界\n"a b"; x\n',)),
        ('chain', ()),
        ('chain', ('one',)),
        ('chain', ('one', '', ' two\n', 'one')),
    ],
)
@pytest.mark.parametrize('token_kind', ['default', 'active', 'cancelled'])
@pytest.mark.parametrize(
    'outcome',
    [
        (False, None, None, None),
        (True, 0, '\n世界\n', ' warning\n'),
        (False, 0, '', ''),
        (True, 1, '', 'diagnostic'),
    ],
)
def test_closed_execution_delegates_and_cleans_up(
    monkeypatch,
    method,
    commands,
    token_kind,
    outcome,
):
    """Delegate unchanged commands and tokens, returning the result only after cleanup."""
    manager = DirectoriesManager('.')
    events = Mock()
    isolate = events.isolate
    events.read.return_value = b'\xffstate'
    events.get.return_value = isolate
    success, returncode, stdout, stderr = outcome
    fields = {
        'success': success,
        'returncode': returncode,
        'stdout': stdout,
        'stderr': stderr,
        'extra': object(),
    }
    result = Mock(**fields)
    expected = result if method == 'run' else [result for _ in commands]
    getattr(isolate, method).return_value = expected
    monkeypatch.setattr(manager, 'read', events.read)
    monkeypatch.setattr(manager, 'get', events.get)
    condition = Mock(return_value=False)
    token = ConditionToken(condition, cancelled=token_kind == 'cancelled')

    actual = getattr(manager, method)(
        *commands,
        **({} if token_kind == 'default' else {'token': token}),
    )

    condition.assert_not_called()
    passed_token = getattr(isolate, method).call_args.kwargs['token']
    if token_kind == 'default':
        assert isinstance(passed_token, DefaultToken)
    else:
        assert passed_token is token
    assert actual is expected
    for result in [actual] if method == 'run' else actual:
        assert {name: getattr(result, name) for name in fields} == fields
    assert events.mock_calls == [
        call.read(),
        call.get(b'\xffstate', token=passed_token),
        getattr(call.isolate, method)(*commands, token=passed_token, exception=False),
        call.isolate.kill(),
    ]


@pytest.mark.parametrize('method', ['run', 'chain'])
@pytest.mark.parametrize('exception', [False, True, ValueError, ValueError('custom')])
def test_closed_execution_forwards_exception_and_cleans_up(monkeypatch, method, exception):
    """Apply the requested failure policy and release the isolate before returning or raising."""
    manager = LocalManager('.', None)
    isolate = Mock(spec=AbstractIsolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    result = SimpleRunResult(False, 7)
    isolate._run.return_value = result
    monkeypatch.setattr(manager, '_get', Mock(return_value=isolate))
    token = SimpleToken()
    error_type = NotSuccessfulRunError if exception is True else ValueError
    expectation = nullcontext() if exception is False else pytest.raises(error_type)

    with expectation as caught:
        actual = getattr(manager, method)('command', token=token, exception=exception)

    assert isolate.mock_calls == [call._run('command', token=token), call.kill()]
    if exception is False:
        assert actual is result if method == 'run' else actual[0] is result
    elif exception is True:
        assert caught.value.result is result
    elif isinstance(exception, BaseException):
        assert caught.value is exception


@pytest.mark.parametrize('method', ['run', 'chain'])
@pytest.mark.parametrize('stage', ['creation', 'preparation', 'command'])
@pytest.mark.parametrize('exception', [False, True, ValueError, ValueError('custom')])
def test_exception_policy_applies_only_to_user_commands(monkeypatch, method, stage, exception):
    """Keep creation and preparation errors separate from the user-command failure policy."""
    manager = LocalManager('.', None, prepare=['prepare'])
    isolate = Mock(spec=AbstractIsolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    prepared = SimpleRunResult(stage != 'preparation', 17, '', 'preparation diagnostic')
    failed = SimpleRunResult(False, 23, '', 'command diagnostic')
    isolate._run.side_effect = [prepared, failed]
    creation_error = OSError('cannot create isolate')
    create = Mock(return_value=isolate)
    if stage == 'creation':
        create.side_effect = creation_error
    monkeypatch.setattr(manager, '_get', create)
    token = SimpleToken()
    error_type = {
        'creation': OSError,
        'preparation': PreparationCommandFailedError,
        'command': NotSuccessfulRunError if exception is True else ValueError,
    }[stage]
    expectation = (
        nullcontext() if stage == 'command' and exception is False
        else pytest.raises(error_type)
    )

    with expectation as caught:
        result = getattr(manager, method)('command', token=token, exception=exception)

    assert token
    creation_token = create.call_args.kwargs['token']
    assert creation_token is token
    create.assert_called_once_with(b'', token=creation_token)
    if stage == 'creation':
        assert caught.value is creation_error
        assert isolate.mock_calls == []
        return

    preparation_token = isolate._run.call_args_list[0].kwargs['token']
    assert preparation_token is creation_token
    expected_calls = [call._run('prepare', token=preparation_token)]
    if stage == 'command':
        expected_calls.append(call._run('command', token=token))
    assert isolate.mock_calls == [*expected_calls, call.kill()]
    if stage == 'preparation':
        assert isinstance(caught.value.__cause__, NotSuccessfulRunError)
        assert caught.value.__cause__.result is prepared
    elif exception is False:
        assert result is failed if method == 'run' else result[0] is failed
    elif exception is True:
        assert caught.value.result is failed
    elif isinstance(exception, BaseException):
        assert caught.value is exception
    else:
        assert 'command' in str(caught.value)
        assert '23' in str(caught.value)


@pytest.mark.parametrize('method', ['run', 'chain'])
@pytest.mark.parametrize('error_type', [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize('exception', [False, True, ValueError])
def test_user_command_interruption_is_preserved_after_cleanup(monkeypatch, method, error_type, exception):
    """Clean up before propagating the exact control exception from a prepared isolate."""
    manager = LocalManager('.', None, prepare=['prepare'])
    isolate = Mock(spec=AbstractIsolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    interruption = error_type('interrupted user command')
    isolate._run.side_effect = [SimpleRunResult(True), interruption]
    monkeypatch.setattr(manager, '_get', Mock(return_value=isolate))
    token = SimpleToken()
    commands = ['command'] if method == 'run' else ['command', 'unreachable']

    with pytest.raises(error_type) as caught:
        getattr(manager, method)(*commands, token=token, exception=exception)

    assert caught.value is interruption
    assert caught.value.__cause__ is None
    preparation_token = isolate._run.call_args_list[0].kwargs['token']
    assert isolate.mock_calls == [
        call._run('prepare', token=preparation_token),
        call._run('command', token=token),
        call.kill(),
    ]


@pytest.mark.parametrize(
    'outcomes',
    [
        ((True, 0), (False, 1), (False, None)),
        ((False, None), (True, 0), (False, 1)),
    ],
)
def test_chain_preserves_mixed_plugin_results(monkeypatch, outcomes):
    """Return successful, failed and skipped plugin results unchanged and in order.

    Save the original order separately to detect mutations of the returned list.
    """
    manager = DirectoriesManager('.')
    isolate = Mock()
    originals = tuple(
        Mock(success=success, returncode=code, extra=object())
        for success, code in outcomes
    )
    extras = [result.extra for result in originals]
    expected = list(originals)
    isolate.chain.return_value = expected
    monkeypatch.setattr(manager, 'read', Mock(return_value=b'state'))
    monkeypatch.setattr(manager, 'get', Mock(return_value=isolate))

    actual = manager.chain('first', 'second', 'third')

    assert actual is expected
    assert len(actual) == len(originals)
    assert all(result is original for result, original in zip(actual, originals))
    assert [(result.success, result.returncode) for result in actual] == list(outcomes)
    assert [result.extra for result in actual] == extras
    isolate.kill.assert_called_once_with()


@pytest.mark.parametrize('method', ['run', 'chain'])
@pytest.mark.parametrize('stage', ['read', 'get', 'execute', 'kill'])
def test_closed_execution_errors_and_retry(monkeypatch, method, stage):
    """Propagate stage errors, clean up created isolates and allow a fresh retry."""
    manager = DirectoriesManager('.')
    events = Mock()
    isolate = events.isolate
    events.read.return_value = b'state'
    events.get.return_value = isolate
    monkeypatch.setattr(manager, 'read', events.read)
    monkeypatch.setattr(manager, 'get', events.get)
    target = {
        'read': events.read,
        'get': events.get,
        'execute': getattr(isolate, method),
        'kill': isolate.kill,
    }[stage]
    error = OSError('stage failed')
    target.side_effect = error

    with pytest.raises(OSError, match='stage failed') as caught:
        getattr(manager, method)('command')

    assert caught.value is error
    expected_calls = [call.read()]
    if stage != 'read':
        creation_token = events.get.call_args.kwargs['token']
        assert isinstance(creation_token, DefaultToken)
        expected_calls.append(call.get(b'state', token=creation_token))
    if stage in ('execute', 'kill'):
        passed_token = getattr(isolate, method).call_args.kwargs['token']
        expected_calls.extend(
            [
                getattr(call.isolate, method)('command', token=passed_token, exception=False),
                call.isolate.kill(),
            ],
        )
    assert events.mock_calls == expected_calls
    events.reset_mock()
    target.side_effect = None
    replacement = Mock()
    events.attach_mock(replacement, 'replacement')
    events.get.return_value = replacement

    result = getattr(manager, method)('retry')

    assert result is getattr(replacement, method).return_value
    passed_token = getattr(replacement, method).call_args.kwargs['token']
    assert events.mock_calls == [
        call.read(),
        call.get(b'state', token=passed_token),
        getattr(call.replacement, method)('retry', token=passed_token, exception=False),
        call.replacement.kill(),
    ]


@pytest.mark.parametrize(
    ('method', 'commands'),
    [('run', ('command',)), ('chain', ('first', 'second')), ('chain', ())],
)
def test_closed_execution_preserves_result_when_cleanup_fails(monkeypatch, method, commands):
    """Return the completed result after an infrastructure failure during cleanup."""
    manager = LocalManager('.', None)
    isolate = Mock(spec=AbstractIsolate)
    completed = SimpleRunResult(True)
    expected = completed if method == 'run' else [completed for _ in commands]
    execute = getattr(isolate, method)
    execute.return_value = expected
    error = InfrastructureError('worker lost during cleanup')
    isolate.kill.side_effect = error
    get = Mock(return_value=isolate)
    monkeypatch.setattr(manager, 'get', get)

    assert getattr(manager, method)(*commands) is expected

    get.assert_called_once()
    execute.assert_called_once()
    isolate.kill.assert_called_once_with()


@pytest.mark.parametrize(('method', 'commands'), [('run', ('command',)), ('chain', ()), ('chain', ('first', 'second'))])
def test_manager_rejects_negative_infrastructure_retries(monkeypatch, tmp_path, method, commands):
    """Validate the retry count before running a command or chain."""
    manager = LocalManager(tmp_path, None)

    def unexpected_setup(*_args, **_options):
        pytest.fail('A negative retry count must fail before isolate setup.')

    monkeypatch.setattr(manager, 'read', unexpected_setup)
    monkeypatch.setattr(manager, '_get', unexpected_setup)
    with pytest.raises(ValueError, match=match('infrastructure_retries must be non-negative, got -1.')):
        getattr(manager, method)(*commands, infrastructure_retries=-1)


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
        manager.get_pool(**parameters)

    if read_error is not None:
        assert caught.value is read_error
    assert len(reads) == (1 if read_error is not None else 0)


@pytest.mark.parametrize('series', ['', []])
@pytest.mark.parametrize('reuse', [False, True])
def test_pool_rejects_empty_series(monkeypatch, tmp_path, series, reuse):
    """Reject empty inputs and close the unused pool without creating an isolate."""
    manager = DirectoriesManager(tmp_path)
    original_get = manager._get
    created = []

    def create_isolate(state, **options):
        isolate = original_get(state, **options)
        created.append(isolate)
        return isolate

    monkeypatch.setattr(manager, '_get', create_isolate)
    pool = manager.get_pool(size=1, reuse=reuse)
    try:
        with pytest.raises(ValueError, match=match('Expected a non-empty command string or a non-empty list of commands.')):
            pool.run(series)
    finally:
        pool.kill()
    assert created == []
    assert not pool.threads[0].is_alive()


@pytest.mark.parametrize('series', ['command', ['first', 'second']])
@pytest.mark.parametrize('reuse', [False, True])
def test_pool_rejects_requests_during_and_after_shutdown(monkeypatch, series, reuse):
    """Report the same shutdown errors while the first kill is pending and after it returns."""
    pool = LocalManager('.', None).get_pool(size=1, reuse=reuse)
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

    pool = manager.get_pool(size=1, reuse=reuse)
    try:
        future = pool.run(series)
    finally:
        pool.kill()

    assert future.done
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
    pool = manager.get_pool(size=1, reuse=reuse)
    try:
        future = pool.run(commands if chain else commands[0])
    finally:
        with shutdown as caught:
            pool.kill()

    assert future.done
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


def test_pool_kill_attempts_all_cleanup_and_reports_errors(monkeypatch, tmp_path):
    """Attempt every cleanup and report failures according to the Python version."""
    gate = Barrier(4, timeout=10)
    original_run = DirectoriesIsolate._run

    def execute(isolate, command, **options):
        gate.wait()
        return original_run(isolate, command, **options)

    monkeypatch.setattr(DirectoriesIsolate, '_run', execute)
    pool = DirectoriesManager(tmp_path).get_pool(size=3, reuse=True)
    first_error = InfrastructureError('first cleanup failed')
    second_error = OSError('second cleanup failed')
    command = shell_join([Path(sys.executable).as_posix(), '-c', "print('finished')"])
    closed = []
    try:
        futures = [pool.run(command) for _ in pool.threads]
        gate.wait()
        isolates = [creator.isolate for creator in pool.creators]
        for isolate, error in zip(isolates, (first_error, second_error, None)):
            close = isolate.kill

            def close_isolate(original=close, current=isolate, failure=error):
                original()
                closed.append(current)
                if failure is not None:
                    raise failure

            monkeypatch.setattr(isolate, 'kill', close_isolate)

        with pytest.raises(ExceptionGroup if sys.version_info >= (3, 11) else InfrastructureError) as caught:
            pool.kill()
    finally:
        if not pool.killed:
            gate.abort()
            pool.kill()

    if sys.version_info >= (3, 11):
        assert caught.value.exceptions == (first_error, second_error)
        assert re.fullmatch(match('Failed to clean up pool isolates.'), caught.value.message) is not None
    else:
        assert caught.value is first_error

    for isolate in isolates:
        assert closed.count(isolate) == 1
        assert not isolate.path.exists()
    for future in futures:
        assert future.done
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
    pool = DirectoriesManager(tmp_path).get_pool(size=size, reuse=True)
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
        assert future.done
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

    pool = manager.get_pool(size=1, reuse=True, infrastructure_retries=1)
    try:
        future = pool.run(command)
        following = pool.run(command)
    finally:
        pool.kill()

    assert future.done
    assert future.exception is cleanup_error
    assert cleanup_error.__context__ is execution_error
    assert future.results == []
    assert following.done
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

    pool = manager.get_pool(size=1, reuse=False, state=b'snapshot')
    try:
        future = pool.run(series)
    finally:
        pool.kill()

    assert future.series == series
    if isinstance(series, list):
        assert future.series is not series
    assert future.done
    assert future.exception is None
    assert [result.stdout for result in future.results] == [f'{label}\n' for label in labels]
    assert future.results == results
    assert all(actual is expected for actual, expected in zip(future.results, results))
    [(operation, submitted, options)] = calls
    assert operation == method
    assert submitted == commands
    assert isinstance(options['token'], DefaultToken)
    assert options == {'token': options['token'], 'exception': False, 'infrastructure_retries': 0, 'state': b'snapshot'}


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

    pool = manager.get_pool(size=1, reuse=reuse, state=snapshot, infrastructure_retries=2)
    try:
        future = pool.run(commands[0] if method == 'run' else list(commands))
    finally:
        pool.kill()

    assert future.done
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


@pytest.mark.parametrize(('method', 'labels'), [('run', ('command',)), ('chain', ('A', 'B', 'C'))])
@pytest.mark.parametrize(
    'scenario',
    [
        pytest.param(('read', None, 1, True), id='read-recovers'),
        pytest.param(('get', b'', 1, True), id='get-recovers-with-empty-snapshot'),
        pytest.param(('execute', b'\x00\xff', 1, True), id='execution-recovers'),
        pytest.param(('execute', b'snapshot', 2, False), id='execution-exhausts-budget'),
        pytest.param(('execute', b'snapshot', 0, False), id='execution-without-retries'),
    ],
)
def test_manager_retries_infrastructure_failure(monkeypatch, tmp_path, method, labels, scenario):  # noqa: PLR0915
    """Retry a direct call with the same inputs and preserve the last result or error."""
    stage, state, infrastructure_retries, recovers = scenario
    manager = LocalManager(tmp_path, None)
    original_read, original_get = manager.read, manager._get
    commands = tuple(shell_join([Path(sys.executable).as_posix(), '-c', f'print({label!r})']) for label in labels)
    token, policy = SimpleToken(), ValueError('command policy')
    attempts = infrastructure_retries + 1
    failures = [InfrastructureError(f'worker lost on attempt {index}') for index in range(attempts - int(recovers))]
    reads, acquisitions, created, closed, executions, completed = [], [], [], [], [], []

    def read_state():
        reads.append(None)
        if stage == 'read' and len(reads) == 1:
            raise failures[0]
        return original_read()

    def create_isolate(snapshot, **options):
        acquisitions.append((snapshot, options['token']))
        if stage == 'get' and len(acquisitions) == 1:
            raise failures[0]
        isolate = original_get(snapshot, **options)
        index = len(created)
        created.append(isolate)
        executions.append([])
        completed.append([])
        run, close = isolate.run, isolate.kill
        failing_command = commands[min(1, len(commands) - 1)]

        def do_execute(command, **run_options):
            executions[index].append((command, run_options))
            if stage == 'execute' and index < len(failures) and command == failing_command:
                raise failures[index]
            result = run(command, **run_options)
            completed[index].append(result)
            return result

        def close_isolate():
            close()
            closed.append(isolate)

        monkeypatch.setattr(isolate, 'run', do_execute)
        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, 'read', read_state)
    monkeypatch.setattr(manager, '_get', create_isolate)

    execute = getattr(manager, method)
    options = {'token': token, 'exception': policy, 'infrastructure_retries': infrastructure_retries, 'state': state}
    if recovers:
        result = execute(*commands, **options)
        if method == 'run':
            assert result is completed[-1][0]
            assert result.stdout == f'{labels[0]}\n'
        else:
            assert [output.stdout for output in result] == [f'{label}\n' for label in labels]
            assert all(actual is original for actual, original in zip(result, completed[-1]))
    else:
        with pytest.raises(InfrastructureError) as caught:
            execute(*commands, **options)
        assert caught.value is failures[-1]

    assert len(reads) == (2 if stage == 'read' else 0)
    snapshot = b'' if state is None else state
    assert len(created) == (attempts if stage == 'execute' else 1)
    assert acquisitions == [(snapshot, token)] * (attempts if stage == 'get' else len(created))
    assert all(actual_token is token for _, actual_token in acquisitions)
    assert closed == created
    for index, attempted in enumerate(executions):
        failed = stage == 'execute' and index < len(failures)
        expected_commands = commands[:2] if failed else commands
        assert attempted == [(command, {'token': token, 'exception': policy}) for command in expected_commands]


@pytest.mark.parametrize(
    ('first_method', 'second_method'),
    [('run', 'run'), ('chain', 'chain'), ('run', 'chain'), ('chain', 'run')],
)
def test_closed_calls_read_fresh_state(monkeypatch, first_method, second_method):
    """Create a new isolate from fresh state for each independent manager call."""
    manager = DirectoriesManager('.')
    first, second = Mock(), Mock()
    read = Mock(side_effect=[b'old', b'new'])
    get = Mock(side_effect=[first, second])
    monkeypatch.setattr(manager, 'read', read)
    monkeypatch.setattr(manager, 'get', get)

    assert (
        getattr(manager, first_method)('one')
        is getattr(first, first_method).return_value
    )
    assert (
        getattr(manager, second_method)('two')
        is getattr(second, second_method).return_value
    )
    assert read.call_count == 2
    first_token = getattr(first, first_method).call_args.kwargs['token']
    second_token = getattr(second, second_method).call_args.kwargs['token']
    assert get.call_args_list == [
        call(b'old', token=first_token),
        call(b'new', token=second_token),
    ]
    first.kill.assert_called_once_with()
    second.kill.assert_called_once_with()
