from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import MethodType
from unittest.mock import MagicMock, Mock, call

import pytest
from cantok import DefaultToken, SimpleToken
from full_match import match

from throng.abstracts.abstract_isolate import AbstractIsolate, ManagerFieldsProvider
from throng.abstracts.meta import (
    BenchmarkResult,
    Benchmarks,
    IsolateMeta,
    IsolateResourcesDescription,
    Resources,
)
from throng.abstracts.results import SimpleRunResult
from throng.errors import (
    InterruptedChainError,
    NotSuccessfulRunError,
    NotSupportedCommandError,
)


@pytest.mark.parametrize('success', [False, True])
@pytest.mark.parametrize('exception', [False, True, ValueError, ValueError('custom'), KeyboardInterrupt, KeyboardInterrupt('custom')])
def test_run_uses_exception_mode_only_for_unsuccessful_result(success, exception):
    """Return successful results unchanged and raise the requested error only on failure."""
    isolate = Mock(spec=AbstractIsolate)
    result = SimpleRunResult(success, 7, 'output', 'diagnostic')
    isolate._run.return_value = result
    token = SimpleToken()
    should_raise = not success and exception is not False
    error_type = (
        NotSuccessfulRunError if exception is True
        else type(exception) if isinstance(exception, BaseException)
        else exception
    )
    expectation = pytest.raises(error_type) if should_raise else nullcontext()

    with expectation as caught:
        actual = AbstractIsolate.run(isolate, 'command', token=token, exception=exception)

    assert isolate.mock_calls == [call._run('command', token=token)]
    if should_raise:
        if isinstance(exception, BaseException):
            assert caught.value is exception
        else:
            assert 'command' in str(caught.value)
            assert '7' in str(caught.value)
        if exception is True:
            assert caught.value.result is result
    else:
        assert actual is result


@pytest.mark.parametrize('error_type', [OSError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize('exception', [False, True, ValueError])
def test_run_preserves_executor_exception(error_type, exception):
    """Keep executor failures intact regardless of the unsuccessful-result policy."""
    isolate = Mock(spec=AbstractIsolate)
    original = error_type('executor failed')
    isolate._run.side_effect = original

    with pytest.raises(error_type) as caught:
        AbstractIsolate.run(isolate, 'command', exception=exception)

    assert caught.value is original
    isolate._run.assert_called_once()
    isolate.kill.assert_not_called()


@pytest.mark.parametrize('token_kind', ['default', 'active', 'cancelled', 'unreadable'])
@pytest.mark.parametrize('exception', [False, True, ValueError])
def test_empty_chain_does_not_inspect_token(token_kind, exception):
    """Return a fresh empty list without execution or cancellation checks."""
    isolate = Mock(spec=AbstractIsolate)
    token = MagicMock()
    token.__bool__.side_effect = AssertionError('The token must not be inspected.')
    options = {
        'default': {},
        'active': {'token': SimpleToken()},
        'cancelled': {'token': SimpleToken(cancelled=True)},
        'unreadable': {'token': token},
    }

    first = AbstractIsolate.chain(isolate, exception=exception, **options[token_kind])
    second = AbstractIsolate.chain(isolate, exception=exception, **options[token_kind])

    assert first == second == []
    assert first is not second
    first.append(SimpleRunResult(True))
    assert second == []
    assert isolate.mock_calls == []
    token.__bool__.assert_not_called()


@pytest.mark.parametrize(
    'commands',
    [('one',), ('one', 'two', 'one'), ('', ' ', 'Привет', 'a\nb', '"a b"; x')],
)
@pytest.mark.parametrize('explicit_token', [False, True])
def test_chain_preserves_commands_results_and_token(commands, explicit_token):
    """Keep command order, plugin results and the same token throughout a chain."""
    isolate = Mock(spec=AbstractIsolate)
    fields = [
        {
            'success': True,
            'returncode': 0,
            'stdout': command,
            'stderr': ' diagnostic\n',
            'extra': object(),
        }
        for command in commands
    ]
    expected = [Mock(**values) for values in fields]
    isolate.run.side_effect = expected
    token = SimpleToken()

    results = AbstractIsolate.chain(
        isolate,
        *commands,
        **({'token': token} if explicit_token else {}),
    )

    passed_token = isolate.run.call_args.kwargs['token']
    if explicit_token:
        assert passed_token is token
    else:
        assert isinstance(passed_token, DefaultToken)
    assert isolate.mock_calls == [
        call.run(command, token=passed_token, exception=False) for command in commands
    ]
    assert len(results) == len(expected)
    assert all(actual is original for actual, original in zip(results, expected))
    for result, values in zip(results, fields):
        assert {name: getattr(result, name) for name in values} == values


@pytest.mark.parametrize('failed_at', [0, 1, 2, 'all'])
@pytest.mark.parametrize('returncode', [0, 1, -9, None])
def test_chain_continues_after_unsuccessful_results(failed_at, returncode):
    """Continue after unsuccessful results when exception mode is disabled."""
    isolate = Mock(spec=AbstractIsolate)
    expected = [
        SimpleRunResult(success=failed_at not in (index, 'all'), returncode=returncode)
        for index in range(3)
    ]
    isolate.run.side_effect = expected

    results = AbstractIsolate.chain(isolate, 'first', 'second', 'third')

    assert isolate.run.call_count == 3
    assert all(actual is original for actual, original in zip(results, expected))
    assert [
        (result.success, result.returncode, result.stdout, result.stderr)
        for result in results
    ] == [
        (failed_at not in (index, 'all'), returncode, None, None) for index in range(3)
    ]


@pytest.mark.parametrize('failed_at', [0, 1, 2])
@pytest.mark.parametrize('exception', [True, ValueError, ValueError('custom')])
def test_chain_stops_at_unsuccessful_result_in_exception_mode(failed_at, exception):
    """Raise through the real run wrapper before executing any later command."""
    isolate = Mock(spec=AbstractIsolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    commands = ['first', 'second', 'third']
    results = [SimpleRunResult(index != failed_at, index) for index in range(3)]
    isolate._run.side_effect = results
    token = SimpleToken()
    error_type = NotSuccessfulRunError if exception is True else ValueError

    with pytest.raises(error_type) as caught:
        AbstractIsolate.chain(isolate, *commands, token=token, exception=exception)

    assert isolate.mock_calls == [
        call._run(command, token=token) for command in commands[:failed_at + 1]
    ]
    if exception is True:
        assert caught.value.result is results[failed_at]
    elif isinstance(exception, BaseException):
        assert caught.value is exception
    else:
        assert commands[failed_at] in str(caught.value)


@pytest.mark.parametrize('completed', [0, 1, 2])
@pytest.mark.parametrize('exception', [True, ValueError, ValueError('custom'), KeyboardInterrupt, KeyboardInterrupt('custom')])
def test_chain_cancellation_raises_requested_exception(completed, exception):
    """Stop at the first cancelled command with the requested exception type or instance."""
    isolate = Mock(spec=AbstractIsolate)
    token = SimpleToken(cancelled=completed == 0)
    commands = ['first', 'second', 'third']

    def execute(command, **_kwargs):
        if command == commands[completed - 1]:
            token.cancel()
        return SimpleRunResult(True)

    isolate.run.side_effect = execute
    error_type = (
        InterruptedChainError if exception is True
        else type(exception) if isinstance(exception, BaseException)
        else exception
    )

    with pytest.raises(error_type) as caught:
        AbstractIsolate.chain(isolate, *commands, token=token, exception=exception)

    assert isolate.mock_calls == [
        call.run(command, token=token, exception=exception) for command in commands[:completed]
    ]
    if isinstance(exception, BaseException):
        assert caught.value is exception
    else:
        assert commands[completed] in str(caught.value)


@pytest.mark.parametrize('exception', [False, True, ValueError, ValueError('custom')])
def test_cancellation_during_last_command_keeps_successful_chain_results(exception):
    """Return all completed results when cancellation leaves no further commands to skip."""
    isolate = Mock(spec=AbstractIsolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    token = SimpleToken()
    commands = ['first', 'second', 'last']
    expected = [SimpleRunResult(True, 0, command, '') for command in commands]

    def execute(command, *, token):
        if command == commands[-1]:
            token.cancel()
        return expected[commands.index(command)]

    isolate._run.side_effect = execute

    results = AbstractIsolate.chain(isolate, *commands, token=token, exception=exception)

    assert not token
    assert len(results) == len(expected)
    assert all(actual is original for actual, original in zip(results, expected))
    assert [
        (result.success, result.returncode, result.stdout, result.stderr) for result in results
    ] == [(True, 0, command, '') for command in commands]
    assert isolate.mock_calls == [call._run(command, token=token) for command in commands]


@pytest.mark.parametrize('method', ['run', 'chain'])
@pytest.mark.parametrize('exception', [True, ValueError, ValueError('custom')])
@pytest.mark.parametrize('explicit_false', [False, True])
def test_exception_policy_does_not_leak_into_later_calls(method, exception, explicit_false):
    """Return failures normally after an earlier call requested an exception."""
    isolate = Mock(spec=AbstractIsolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    first = SimpleRunResult(False, 7, '', 'first failure')
    second = SimpleRunResult(False, 9, '', 'second failure')
    isolate._run.side_effect = [first, second]
    error_type = NotSuccessfulRunError if exception is True else ValueError

    with pytest.raises(error_type) as caught:
        getattr(isolate, method)('first', exception=exception)
    actual = getattr(isolate, method)('second', **({'exception': False} if explicit_false else {}))

    assert actual is second if method == 'run' else actual[0] is second
    assert [entry.args[0] for entry in isolate._run.call_args_list] == ['first', 'second']
    if exception is True:
        assert caught.value.result is first
    elif isinstance(exception, BaseException):
        assert caught.value is exception
    isolate.kill.assert_not_called()


@pytest.mark.parametrize('method', ['run', 'chain'])
def test_successive_command_failures_keep_independent_diagnostics(method):
    """Keep earlier exceptions tied to their own command and result after later failures."""
    isolate = Mock(spec=AbstractIsolate)
    isolate.run = MethodType(AbstractIsolate.run, isolate)
    isolate.chain = MethodType(AbstractIsolate.chain, isolate)
    first = SimpleRunResult(False, 7, 'first output', 'first diagnostic')
    second = SimpleRunResult(False, 9, 'second output', 'second diagnostic')
    isolate._run.side_effect = [first, second]

    with pytest.raises(NotSuccessfulRunError) as first_error:
        getattr(isolate, method)('first command', exception=True)
    first_message = str(first_error.value)
    with pytest.raises(NotSuccessfulRunError) as second_error:
        getattr(isolate, method)('second command', exception=True)

    assert first_error.value is not second_error.value
    assert first_error.value.result is first
    assert second_error.value.result is second
    assert str(first_error.value) == first_message
    assert 'first command' in first_message
    assert '7' in first_message
    assert 'second command' in str(second_error.value)
    assert '9' in str(second_error.value)
    second.stderr = 'annotated diagnostic'
    assert first_error.value.result.stderr == 'first diagnostic'
    assert first_error.value.__context__ is None
    assert second_error.value.__context__ is None
    assert isolate._run.call_count == 2
    isolate.kill.assert_not_called()


@pytest.mark.parametrize(
    ('command_count', 'completed'),
    [(1, 0), (4, 0), (4, 1), (4, 2), (4, 4)],
)
@pytest.mark.parametrize('success', [False, True])
def test_chain_keeps_completed_results_when_cancelled(
    command_count,
    completed,
    success,
):
    """Keep completed results and mark every command skipped after cancellation."""
    commands = ('first', 'second', 'third', 'fourth')[:command_count]
    token = SimpleToken(cancelled=completed == 0)
    isolate = Mock(spec=AbstractIsolate)
    executed = []

    def execute(_command, *, token, exception):
        assert exception is False
        result = SimpleRunResult(success, 0 if success else 1)
        executed.append(result)
        if len(executed) == completed:
            token.cancel()
        return result

    isolate.run.side_effect = execute

    results = AbstractIsolate.chain(isolate, *commands, token=token)

    assert isolate.mock_calls == [
        call.run(command, token=token, exception=False) for command in commands[:completed]
    ]
    assert len(results) == len(commands)
    assert all(
        result is executed[index] for index, result in enumerate(results[:completed])
    )
    assert results[completed:] == [SimpleRunResult(False) for _ in commands[completed:]]
    assert (
        len({id(result) for result in results[completed:]}) == len(commands) - completed
    )


def test_skipped_results_are_independent():
    """Allow callers to update one skipped result without changing its neighbors."""
    isolate = Mock(spec=AbstractIsolate)

    results = AbstractIsolate.chain(
        isolate,
        'one',
        'two',
        token=SimpleToken(cancelled=True),
    )
    results[0].stdout = 'annotated'

    assert results[1].stdout is None
    assert isolate.mock_calls == []


@pytest.mark.parametrize('cancel_first', [False, True])
def test_chains_do_not_share_results_or_cancellation(cancel_first):
    """Start each chain independently while preserving repeated plugin objects."""
    isolate = Mock(spec=AbstractIsolate)
    expected = SimpleRunResult(True)
    isolate.run.return_value = expected

    first = AbstractIsolate.chain(
        isolate,
        'one',
        'two',
        token=SimpleToken(cancelled=cancel_first),
    )
    second = AbstractIsolate.chain(isolate, 'one', 'two')

    assert first is not second
    assert second[0] is expected
    assert second[1] is expected
    assert isolate.run.call_count == (2 if cancel_first else 4)


@pytest.mark.parametrize('position', [0, 1, 2])
@pytest.mark.parametrize(
    'error_type',
    [RuntimeError, NotSupportedCommandError, KeyboardInterrupt],
)
def test_chain_stops_on_execution_exception(position, error_type):
    """Stop at an execution exception and propagate the original cause."""
    isolate = Mock(spec=AbstractIsolate)
    error = error_type('execution failed')
    isolate.run.side_effect = [SimpleRunResult(True)] * position + [error]
    token = SimpleToken()
    commands = ('one', 'two', 'three')

    with pytest.raises(error_type) as caught:
        AbstractIsolate.chain(isolate, *commands, token=token)

    assert caught.value is error
    assert isolate.mock_calls == [
        call.run(command, token=token, exception=False) for command in commands[: position + 1]
    ]


@pytest.mark.parametrize('completed', [0, 1])
def test_chain_stops_on_token_exception(completed):
    """Do not execute a command whose cancellation check failed."""
    isolate = Mock(spec=AbstractIsolate)
    token = MagicMock()
    error = RuntimeError('token failed')
    token.__bool__.side_effect = [True] * completed + [error]

    with pytest.raises(RuntimeError) as caught:
        AbstractIsolate.chain(isolate, 'one', 'two', token=token)

    assert caught.value is error
    assert isolate.run.call_count == completed
    isolate.kill.assert_not_called()


def test_destructor_delegates_cleanup():
    """Delegate final resource cleanup to the concrete isolate implementation."""
    isolate = Mock(spec=AbstractIsolate)

    AbstractIsolate.__del__(isolate)

    assert isolate.mock_calls == [call.kill()]


def test_isolate_requires_concrete_operations():
    """Require plugins to implement operations and metadata providers."""
    assert AbstractIsolate.__abstractmethods__ == {
        '_run', 'read', 'kill', 'install', 'get_benchmarks', 'get_resources_description', 'get_id',
    }
    with pytest.raises(TypeError, match='abstract'):
        AbstractIsolate()


@pytest.mark.parametrize('explicit_init', [False, True])
def test_isolate_subclasses_need_no_preparation_constructor(explicit_init):
    """Construct isolates without preparation, including a no-argument super call."""
    methods = {name: Mock() for name in ('_run', 'read', 'kill', 'install')}
    methods['get_benchmarks'] = Mock(return_value=Benchmarks(None, None))
    methods['get_resources_description'] = Mock(return_value=IsolateResourcesDescription(shared=False, shared_with=None, internet=False))
    methods['get_id'] = Mock(return_value='test-isolate')
    if explicit_init:
        methods['__init__'] = lambda self: super(type(self), self).__init__()
    isolate_type = type('LegacyIsolate', (AbstractIsolate,), methods)

    isolate = isolate_type()

    methods['_run'].assert_not_called()
    methods['kill'].assert_not_called()
    methods['get_benchmarks'].assert_not_called()
    methods['get_resources_description'].assert_not_called()
    methods['get_id'].assert_not_called()
    isolate.kill()


@pytest.mark.parametrize(
    ('benchmark_case', 'shared', 'shared_with', 'internet', 'equivalent'),
    [
        ('none', False, None, False, None), ('both', False, None, True, 1.5),
        ('none', True, None, False, 2.0), ('both', True, None, True, None),
        ('none', True, (), False, 0.0), ('both', True, (), True, 1.5),
        ('none', True, ('peer-b', 'peer-a'), False, None), ('both', True, ('peer-b', 'peer-a'), True, 2.0),
        ('single_only', True, None, False, 1.5), ('multi_only', True, None, True, None),
        ('zero_int_single', True, None, False, 0.0), ('zero_float_multi', True, None, True, 0.5),
    ],
)
def test_meta_preserves_id_and_resource_metadata(benchmark_case, shared, shared_with, internet, equivalent):
    """Assemble complete or partial metadata without treating zero as missing data.

    Distinct measurements expose swapped fields; None and an empty peer tuple
    retain their different meanings; equivalents keep None distinct from zero.
    Opaque mixed-case IDs and unsorted peers must pass through unchanged.
    Define measurement expectations as raw tuples before constructing any
    models: a faulty constructor must not silently change both the actual and
    expected slots or turn a zero score into one. A non-UTC timestamp with
    microseconds exposes precision loss; inspect tzinfo separately because
    datetime equality compares instants rather than offsets. Aliased operation
    methods record unexpected work or cleanup by the wrapper; the inherited
    destructor runs later.
    """
    when = datetime(2026, 10, 19, 12, 3, 7, 123456, tzinfo=timezone(timedelta(hours=3)))
    single = (123.5, when, '0.0.2', 'benchset', 1.25)
    multi = (456.5, when + timedelta(days=1), 'custom-3', 'other-suite', 2.5)
    expected_single, expected_multi = {
        'none': (None, None),
        'both': (single, multi),
        'single_only': (single, None),
        'multi_only': (None, multi),
        'zero_int_single': ((0, when, '0.0.2', 'benchset', 0.0), None),
        'zero_float_multi': (None, (0.0, when, '0.0.2', 'benchset', 0.0)),
    }[benchmark_case]
    benchmarks = Benchmarks(
        BenchmarkResult(*expected_single) if expected_single is not None else None,
        BenchmarkResult(*expected_multi) if expected_multi is not None else None,
        equivalent,
    )

    class MetadataIsolate(AbstractIsolate):
        def __init__(self):
            self.operations = []

        def get_id(self):
            return 'Mixed-Case:Isolate-A'

        def get_benchmarks(self):
            return benchmarks

        def get_resources_description(self):
            return IsolateResourcesDescription(shared, shared_with, internet)

        def kill(self, *_args, **_kwargs):
            self.operations.append('unexpected work')

        _run = read = install = kill

    isolate = MetadataIsolate()

    actual = isolate.meta
    assert actual == IsolateMeta(
        id='Mixed-Case:Isolate-A',
        resources=Resources(
            benchmarks=benchmarks,
            shared=shared,
            shared_with=shared_with,
            internet=internet,
        ),
    )
    assert actual.id == 'Mixed-Case:Isolate-A'
    assert actual.resources.shared is shared
    assert actual.resources.shared_with == shared_with
    assert actual.resources.internet is internet
    assert actual.resources.benchmarks == benchmarks
    assert actual.resources.benchmarks.equivalent == equivalent
    for actual_result, expected_result in (
        (actual.resources.benchmarks.single_core, expected_single),
        (actual.resources.benchmarks.multi_core, expected_multi),
    ):
        if expected_result is None:
            assert actual_result is None
        else:
            assert actual_result is not None
            assert (
                actual_result.number,
                actual_result.when,
                actual_result.benchmarker_version,
                actual_result.benchmarker,
                actual_result.equivalent,
            ) == expected_result
            assert actual_result.when.tzinfo == expected_result[1].tzinfo
    assert isolate.operations == []


@pytest.mark.parametrize('provider_name', ['get_resources_description', 'get_benchmarks', 'get_id'])
@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt, SystemExit])
def test_meta_provider_failure_and_recovery(provider_name, error_type):
    """Propagate each provider's original error and allow a clean retry on the same isolate.

    The local source raises normal or control-flow exceptions without using
    mocks. Its operation list detects wrapper work on either attempt; check it
    while the isolate is alive, before the inherited destructor calls kill.
    """
    benchmarks = Benchmarks(BenchmarkResult(17, datetime(2026, 10, 19, tzinfo=timezone.utc), '0.0.2'), None)
    failure = error_type('metadata unavailable')
    original_error = failure

    class RecoveringIsolate(AbstractIsolate):
        def __init__(self):
            self.operations = []

        def get_id(self):
            if provider_name == 'get_id' and failure is not None:
                raise failure
            return 'recovering-isolate'

        def get_benchmarks(self):
            if provider_name == 'get_benchmarks' and failure is not None:
                raise failure
            return benchmarks

        def get_resources_description(self):
            if provider_name == 'get_resources_description' and failure is not None:
                raise failure
            return IsolateResourcesDescription(True, ('peer',), True)

        def kill(self, *_args, **_kwargs):
            self.operations.append('unexpected work')

        _run = read = install = kill

    isolate = RecoveringIsolate()
    with pytest.raises(error_type) as caught:
        _ = isolate.meta

    assert caught.value is original_error
    assert isolate.operations == []

    failure = None
    assert isolate.meta == IsolateMeta('recovering-isolate', Resources(benchmarks, True, ('peer',), True))
    assert isolate.operations == []


def test_meta_does_not_mix_data_between_isolates():
    """Keep alternating metadata reads and saved values independent across instances.

    A local concrete source stores real values per instance. Different data on
    the same class exposes accidental class-wide state without mocking getters,
    requiring new containers or defining how provider updates should be cached.
    """
    when = datetime(2026, 10, 19, tzinfo=timezone.utc)
    first_benchmarks = Benchmarks(BenchmarkResult(11, when, 'first-version'), None)
    second_benchmarks = Benchmarks(None, BenchmarkResult(29.5, when + timedelta(days=1), 'second-version', 'other-suite'))

    class IndependentMetadataIsolate(AbstractIsolate):
        def __init__(self, identifier, benchmarks, description):
            self.identifier = identifier
            self.benchmarks = benchmarks
            self.description = description
            self.operations = []

        def get_id(self):
            return self.identifier

        def get_benchmarks(self):
            return self.benchmarks

        def get_resources_description(self):
            return self.description

        def kill(self, *_args, **_kwargs):
            self.operations.append('unexpected work')

        _run = read = install = kill

    first = IndependentMetadataIsolate('first', first_benchmarks, IsolateResourcesDescription(True, ('peer-a',), True))
    second = IndependentMetadataIsolate('second', second_benchmarks, IsolateResourcesDescription(False, None, False))
    expected_first = IsolateMeta('first', Resources(first_benchmarks, True, ('peer-a',), True))
    expected_second = IsolateMeta('second', Resources(second_benchmarks, False, None, False))

    saved_first = first.meta
    assert saved_first == expected_first
    saved_second = second.meta
    assert saved_second == expected_second
    assert first.meta == expected_first
    assert second.meta == expected_second
    assert saved_first == expected_first
    assert saved_second == expected_second
    assert first.operations == second.operations == []


@pytest.mark.parametrize('declared', ['/opt/python', None, 0, '', b'/usr/bin/python', object()])
def test_get_python_delegates_to_manager_at_call_time(declared):
    """Report the manager's current Python declaration without caching or altering it.

    The isolate stores the manager and forwards each call, so replacing the
    manager's answer between calls must change the isolate's answer and a
    missing declaration must stay None instead of becoming a placeholder.
    Answers are compared by identity because falsy declarations (0, '') must
    survive the delegation untouched — an equality check would not prove
    that. Repeated calls must reach the manager one-to-one and leave the
    isolate's own state unchanged.
    """
    manager = Mock()
    manager.get_python.return_value = declared

    class PythonIsolate(AbstractIsolate):
        def __init__(self, manager):
            self.manager = manager

        def get_id(self):
            return 'python-isolate'

        def get_benchmarks(self):
            return Benchmarks(None, None)

        def get_resources_description(self):
            return IsolateResourcesDescription(True, None, True)

        def kill(self, *_args, **_kwargs):
            pass

        _run = read = install = kill

    isolate = PythonIsolate(manager)
    state_before = vars(isolate).copy()

    assert isolate.get_python() is declared
    manager.get_python.assert_called_once_with()

    manager.get_python.return_value = '/opt/another-python'
    assert isolate.get_python() == '/opt/another-python'
    assert isolate.get_python() == '/opt/another-python'
    assert manager.mock_calls == [call.get_python()] * 3
    assert vars(isolate) == state_before
    assert isolate.get_id() == 'python-isolate'


def test_legacy_isolate_without_manager_fails_loudly():
    """An isolate that never assigned a manager must fail loudly on get_python().

    Third-party isolates written before the wiring change never assign
    ``self.manager`` — the attribute exists only as a class annotation. Such an
    isolate must still construct (the no-preparation-constructor contract), but
    ``get_python()`` has to raise ``AttributeError`` mentioning ``manager``
    instead of silently answering ``None``. The neighbouring failures —
    ``manager`` set to ``None`` or a provider without the method — raise about
    ``get_python`` instead, so the test tells the two places apart. The base
    class must also keep creating no instance state and expose no class-level
    default that could mask a missing wiring.
    """
    methods = {name: Mock() for name in ('_run', 'read', 'kill', 'install')}
    methods['get_benchmarks'] = Mock(return_value=Benchmarks(None, None))
    methods['get_resources_description'] = Mock(return_value=IsolateResourcesDescription(shared=False, shared_with=None, internet=False))
    methods['get_id'] = Mock(return_value='legacy-isolate')
    isolate_type = type('LegacyIsolate', (AbstractIsolate,), methods)
    isolate = isolate_type()

    assert vars(isolate) == {}
    assert hasattr(AbstractIsolate, 'manager') is False

    with pytest.raises(AttributeError, match=match("'LegacyIsolate' object has no attribute 'manager'")):
        isolate.get_python()

    # The rest of the API keeps working and does not lazily create the attribute.
    assert isolate.get_id() == 'legacy-isolate'
    assert hasattr(isolate, 'manager') is False

    isolate.manager = None
    with pytest.raises(AttributeError, match=match("'NoneType' object has no attribute 'get_python'")):
        isolate.get_python()

    class ProviderWithoutMethod:
        pass

    isolate.manager = ProviderWithoutMethod()
    with pytest.raises(AttributeError, match=match("'ProviderWithoutMethod' object has no attribute 'get_python'")):
        isolate.get_python()


@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt])
@pytest.mark.parametrize('error_kind', ['instance', 'type'])
def test_get_python_propagates_provider_error_by_identity_without_caching(error_type, error_kind):
    """Forward a manager failure from get_python() unchanged and without memorizing it.

    The delegation is a bare forward, so a raising manager must make the
    isolate raise the very same exception — no wrapping, no ``or None``
    fallback. KeyboardInterrupt also catches ``except Exception`` guards, and
    a repaired provider must answer normally on the next call, proving the
    failure was neither cached nor memorized.
    """
    provider = Mock()
    failure = error_type('manager exploded') if error_kind == 'instance' else error_type
    provider.get_python.side_effect = failure

    class PythonIsolate(AbstractIsolate):
        def __init__(self, manager):
            self.manager = manager

        def get_id(self):
            return 'python-isolate'

        def get_benchmarks(self):
            return Benchmarks(None, None)

        def get_resources_description(self):
            return IsolateResourcesDescription(True, None, True)

        def kill(self, *_args, **_kwargs):
            pass

        _run = read = install = kill

    isolate = PythonIsolate(provider)

    with pytest.raises(error_type) as caught:
        isolate.get_python()
    if error_kind == 'instance':
        # The very same exception object must surface, not a copy or a wrapper.
        assert caught.value is failure
    # For the 'type' case pytest.raises(error_type) already proves the exact
    # exception class crossed the delegation boundary unchanged.

    provider.get_python.side_effect = None
    provider.get_python.return_value = '/repaired/python'
    assert isolate.get_python() == '/repaired/python'
    assert provider.get_python.call_count == 2


def test_get_python_touches_only_protocol_member():
    """Answer get_python() without reading any other attribute of the manager.

    ManagerFieldsProvider declares exactly one method, and the delegation must
    stay that narrow: a provider that rejects every other attribute proves the
    isolate does not peek at manager fields (path, lock, exclude, ...). A Mock
    provider cannot show this because it happily answers any attribute, and
    type checking is static only — this is the runtime proof.
    """
    class ExclusiveProvider:
        def __init__(self):
            self.peeked = []

        def get_python(self):
            return '/opt/python'

        def __getattr__(self, name):
            self.peeked.append(name)
            raise AssertionError(f'The delegation must not read {name!r}.')

    provider = ExclusiveProvider()

    class PythonIsolate(AbstractIsolate):
        def __init__(self, manager):
            self.manager = manager

        def get_id(self):
            return 'python-isolate'

        def get_benchmarks(self):
            return Benchmarks(None, None)

        def get_resources_description(self):
            return IsolateResourcesDescription(True, None, True)

        def kill(self, *_args, **_kwargs):
            pass

        _run = read = install = kill

    isolate = PythonIsolate(provider)

    assert isolate.get_python() == '/opt/python'
    assert provider.peeked == []


def test_manager_fields_provider_protocol_composition():
    """Pin the exported protocol to exactly one deliberately non-runtime member.

    ManagerFieldsProvider is a public extension point: adding a member would
    silently break every third-party manager that implements it structurally,
    so the composition is pinned here. The protocol is intentionally NOT
    runtime_checkable — third-party managers are not required to register
    anything — and the test documents that decision.
    """
    assert sorted(name for name in vars(ManagerFieldsProvider) if not name.startswith('_')) == ['get_python']
    assert ManagerFieldsProvider._is_protocol is True
    assert ManagerFieldsProvider._is_runtime_protocol is False
    with pytest.raises(TypeError):
        isinstance(object(), ManagerFieldsProvider)


def test_get_python_follows_reassigned_manager_attribute():
    """Resolve the manager attribute at every call instead of caching it.

    The base class defines no __init__, so the only way an implementation can
    'capture' a provider is by caching the bound method or value at
    construction time. Reassigning the attribute must change the answer from
    the next call on.
    """
    first = Mock()
    first.get_python.return_value = '/first/python'
    second = Mock()
    second.get_python.return_value = '/second/python'

    class PythonIsolate(AbstractIsolate):
        def __init__(self, manager):
            self.manager = manager

        def get_id(self):
            return 'python-isolate'

        def get_benchmarks(self):
            return Benchmarks(None, None)

        def get_resources_description(self):
            return IsolateResourcesDescription(True, None, True)

        def kill(self, *_args, **_kwargs):
            pass

        _run = read = install = kill

    isolate = PythonIsolate(first)
    assert isolate.get_python() == '/first/python'

    isolate.manager = second
    assert isolate.get_python() == '/second/python'


def test_isolates_answer_from_own_managers_independently():
    """Keep two isolates on two managers from sharing any cached answer.

    The manager is an instance attribute, but a future class-level cache or a
    shared state would leak one isolate's declaration into another. Interleaved
    calls with changing answers prove each isolate sees only its own manager,
    one call per query.
    """
    first_manager = Mock()
    first_manager.get_python.return_value = '/first/python'
    second_manager = Mock()
    second_manager.get_python.return_value = '/second/first'

    class PythonIsolate(AbstractIsolate):
        def __init__(self, manager):
            self.manager = manager

        def get_id(self):
            return 'python-isolate'

        def get_benchmarks(self):
            return Benchmarks(None, None)

        def get_resources_description(self):
            return IsolateResourcesDescription(True, None, True)

        def kill(self, *_args, **_kwargs):
            pass

        _run = read = install = kill

    first = PythonIsolate(first_manager)
    second = PythonIsolate(second_manager)

    assert first.get_python() == '/first/python'
    assert second.get_python() == '/second/first'

    second_manager.get_python.return_value = '/second/second'
    assert first.get_python() == '/first/python'
    assert second.get_python() == '/second/second'

    assert first_manager.mock_calls == [call.get_python()] * 2
    assert second_manager.mock_calls == [call.get_python()] * 2
