import sys
from contextlib import ExitStack
from pathlib import Path
from shlex import join as shell_join
from typing import Optional, Type, Union

import pytest
from cantok import AbstractToken, DefaultToken, SimpleToken
from typing_extensions import assert_type

from throng import AbstractManager
from throng.extensions.directories.manager import DirectoriesManager
from throng.extensions.local.manager import LocalManager


@pytest.mark.mypy_testing
def test_manager_run_argument_types(tmp_path: Path) -> None:
    """Check the supported snapshot and retry arguments and the result type of a direct run."""
    manager: AbstractManager = LocalManager(tmp_path, None)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])

    assert manager.run(command).success
    result = manager.run(command, state=b'\x00\xff', infrastructure_retries=2)
    reveal_type(result)  # R: throng.abstracts.results.RunResultProtocol
    assert result.success
    assert manager.run(command, state=b'', infrastructure_retries=0).success
    assert manager.run(command, state=None).success
    assert manager.run(command, DefaultToken(), False, 2, b'snapshot').success

    assert manager.run(command, state='snapshot').success  # E: [arg-type]
    assert manager.run(command, infrastructure_retries=1.5).success  # E: [arg-type]
    with pytest.raises(TypeError):
        manager.run(command, infrastructure_retries='two')  # E: [arg-type]


@pytest.mark.mypy_testing
def test_manager_chain_argument_types(tmp_path: Path) -> None:
    """Check the keyword-only snapshot and retry arguments and the result type of a direct chain."""
    manager: AbstractManager = LocalManager(tmp_path, None)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])

    assert [result.success for result in manager.chain(command, command)] == [True, True]
    results = manager.chain(command, command, state=b'\x00\xff', infrastructure_retries=2)
    reveal_type(results)  # R: builtins.list[throng.abstracts.results.RunResultProtocol]
    assert [result.success for result in results] == [True, True]
    assert [result.success for result in manager.chain(command, state=b'', infrastructure_retries=0)] == [True]
    assert [result.success for result in manager.chain(command, state=None)] == [True]

    assert [result.success for result in manager.chain(command, state='snapshot')] == [True]  # E: [arg-type]
    assert [result.success for result in manager.chain(command, infrastructure_retries=1.5)] == [True]  # E: [arg-type]
    with pytest.raises(TypeError):
        manager.chain(command, infrastructure_retries='two')  # E: [arg-type]
    with pytest.raises(TypeError):
        manager.chain(command, 2)  # E: [arg-type]
    with pytest.raises(TypeError):
        manager.chain(command, b'snapshot')  # E: [arg-type]


@pytest.mark.mypy_testing
def test_scope_accepts_token(tmp_path: Path) -> None:
    """Run a command through each supported scope form and check the optional snapshot type."""
    manager: AbstractManager = LocalManager(tmp_path, None)
    token: AbstractToken = SimpleToken()
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])

    reveal_type(manager.scope.state)  # R: Union[builtins.bytes, None]
    assert manager.scope.state is None
    with manager.scope() as isolate:
        assert isolate.run(command).success
    with manager.scope(SimpleToken()) as isolate:
        assert isolate.run(command).success
    with manager.scope(SimpleToken(), b'snapshot') as isolate:
        assert isolate.run(command).success
    with manager.scope(token) as isolate:
        assert isolate.run(command).success
    with manager.scope(token=token) as isolate:
        assert isolate.run(command).success
    with manager.scope as isolate:
        assert isolate.run(command).success


@pytest.mark.mypy_testing
def test_scope_rejects_incompatible_arguments(tmp_path: Path) -> None:
    """Check scope argument diagnostics, runtime storage and unknown keyword rejection."""
    manager: AbstractManager = LocalManager(tmp_path, None)
    invalid_state = SimpleToken()

    assert manager.scope(None).token is None  # E: [arg-type]
    assert manager.scope(token=None).token is None  # E: [arg-type]
    assert manager.scope('invalid').token == 'invalid'  # E: [arg-type]
    assert manager.scope(token='invalid').token == 'invalid'  # E: [arg-type]
    assert manager.scope(SimpleToken(), invalid_state).state is invalid_state  # E: [arg-type]
    with pytest.raises(TypeError):
        manager.scope(unknown=True)  # E: [call-arg]


@pytest.mark.mypy_testing
def test_manager_pool_argument_types(tmp_path: Path) -> None:
    """Type-check factory arguments and close every pool constructed at runtime."""
    manager: AbstractManager = LocalManager(tmp_path, None)

    with ExitStack() as shutdown:
        pool = manager.pool(size=1, reuse=True, state=b'', infrastructure_retries=2)
        shutdown.callback(pool.kill)
        reveal_type(pool)  # R: throng.abstracts.pool.pool.IsolatePool
        assert pool.state == b''
        assert pool.infrastructure_retries == 2

        pool_with_string_reuse = manager.pool(size=1, reuse='yes')  # E: [arg-type]
        shutdown.callback(pool_with_string_reuse.kill)
        assert pool_with_string_reuse.creators[0].reuse == 'yes'

        pool_with_string_state = manager.pool(size=1, reuse=True, state='snapshot')  # E: [arg-type]
        shutdown.callback(pool_with_string_state.kill)
        assert pool_with_string_state.state == 'snapshot'

        with pytest.raises(TypeError):
            manager.pool(size='one', reuse=True)  # E: [arg-type]
        with pytest.raises(TypeError):
            manager.pool(size=1, reuse=True, infrastructure_retries='two')  # E: [arg-type]

    assert pool.killed
    assert pool_with_string_reuse.killed
    assert pool_with_string_state.killed


@pytest.mark.mypy_testing
def test_manager_pool_fast_exit_argument_types(tmp_path: Path) -> None:
    """Type-check the fast-exit factory arguments and their runtime storage.

    The invalid calls still construct a pool at runtime because the constructor
    does not validate these settings. The test therefore closes every created
    pool and relies on mypy only for the argument diagnostics.
    """
    manager: AbstractManager = LocalManager(tmp_path, None)

    with ExitStack() as shutdown:
        explicit = manager.pool(
            size=1,
            reuse=True,
            exit_fast_if_exception=ValueError,
            indicate_fast_exit=RuntimeError,
            original_exit_exception_wins=False,
        )
        shutdown.callback(explicit.kill)
        assert_type(explicit.exit_fast_if_exception, Union[bool, Type[BaseException]])
        assert_type(explicit.exit_fast_if_exception, bool)  # E: [assert-type]
        assert_type(explicit.indicate_fast_exit, Union[bool, Type[BaseException]])
        assert_type(explicit.indicate_fast_exit, bool)  # E: [assert-type]
        assert_type(explicit.original_exit_exception_wins, bool)
        assert explicit.exit_fast_if_exception is ValueError
        assert explicit.indicate_fast_exit is RuntimeError
        assert explicit.original_exit_exception_wins is False

        defaults = manager.pool(size=1, reuse=True)
        shutdown.callback(defaults.kill)
        assert defaults.exit_fast_if_exception is True
        assert defaults.indicate_fast_exit is True
        assert defaults.original_exit_exception_wins is True

        invalid_exit = manager.pool(size=1, reuse=True, exit_fast_if_exception=object)  # E: [arg-type]
        shutdown.callback(invalid_exit.kill)

        invalid_indicate = manager.pool(size=1, reuse=True, indicate_fast_exit=object)  # E: [arg-type]
        shutdown.callback(invalid_indicate.kill)

        invalid_exit_string = manager.pool(size=1, reuse=True, exit_fast_if_exception='invalid')  # E: [arg-type]
        shutdown.callback(invalid_exit_string.kill)

        invalid_indicate_instance = manager.pool(size=1, reuse=True, indicate_fast_exit=ValueError())  # E: [arg-type]
        shutdown.callback(invalid_indicate_instance.kill)

        invalid_wins = manager.pool(size=1, reuse=True, original_exit_exception_wins=object)  # E: [arg-type]
        shutdown.callback(invalid_wins.kill)

        invalid_wins_string = manager.pool(size=1, reuse=True, original_exit_exception_wins='invalid')  # E: [arg-type]
        shutdown.callback(invalid_wins_string.kill)

        fast_pool = manager.pool(size=1, reuse=True)
        fast_result = fast_pool.kill(fast=True)
        reveal_type(fast_result)  # R: builtins.bool
        assert fast_result is False


@pytest.mark.mypy_testing
def test_manager_get_python_optional_return_type(tmp_path: Path) -> None:
    """Check that the base contract reports the Python path as optional.

    A manager that does not override get_python() must be typed as returning
    Optional[str] so that consumers handle the absent declaration. The
    concrete LocalManager instance supplies the runtime value, while the
    rejected call shows the diagnostic a str-only consumer would receive.
    """
    manager: AbstractManager = LocalManager(tmp_path, None)
    reveal_type(manager.get_python())  # R: Union[builtins.str, None]
    assert manager.get_python() == sys.executable

    def requires_str(value: str) -> str:
        return value

    assert requires_str(manager.get_python()) == sys.executable  # E: [arg-type]


@pytest.mark.mypy_testing
def test_builtin_managers_get_python_str_return_type(tmp_path: Path) -> None:
    """Check that both builtin plugins narrow the optional declaration to str.

    The overrides promise a concrete interpreter path, so callers of
    LocalManager and DirectoriesManager receive a plain str without optional
    handling.
    """
    local = LocalManager(tmp_path, None)
    directories = DirectoriesManager(tmp_path)
    reveal_type(local.get_python())  # R: builtins.str
    reveal_type(directories.get_python())  # R: builtins.str
    assert local.get_python() == sys.executable
    assert directories.get_python() == sys.executable


@pytest.mark.mypy_testing
def test_get_python_override_return_type_must_be_compatible(tmp_path: Path) -> None:
    """Check that a plugin override keeps the declared optional return type.

    The int override is rejected by mypy with an override diagnostic but still
    executes at runtime, so the test asserts the runtime value. The
    Optional[str] override is the accepted variant and must stay clean.
    """
    class InvalidPluginManager(AbstractManager):
        def _get(self, state, token=DefaultToken()):  # noqa: B008
            raise NotImplementedError

        def read(self):
            return b''

        def get_python(self) -> int:  # E: [override]
            return 1

    class OptionalPluginManager(AbstractManager):
        def _get(self, state, token=DefaultToken()):  # noqa: B008
            raise NotImplementedError

        def read(self):
            return b''

        def get_python(self) -> Optional[str]:
            return None

    invalid = InvalidPluginManager(tmp_path)
    assert invalid.get_python() == 1
    assert OptionalPluginManager(tmp_path).get_python() is None
