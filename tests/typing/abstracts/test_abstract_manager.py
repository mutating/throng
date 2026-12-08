import sys
from contextlib import ExitStack
from pathlib import Path
from shlex import join as shell_join

import pytest
from cantok import AbstractToken, DefaultToken, SimpleToken

from throng import AbstractManager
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
def test_manager_get_pool_argument_types(tmp_path: Path) -> None:
    """Type-check factory arguments and close every pool constructed at runtime."""
    manager: AbstractManager = LocalManager(tmp_path, None)

    with ExitStack() as shutdown:
        pool = manager.get_pool(size=1, reuse=True, state=b'', infrastructure_retries=2)
        shutdown.callback(pool.kill)
        reveal_type(pool)  # R: throng.abstracts.pool.pool.IsolatePool
        assert pool.state == b''
        assert pool.infrastructure_retries == 2

        pool_with_string_reuse = manager.get_pool(size=1, reuse='yes')  # E: [arg-type]
        shutdown.callback(pool_with_string_reuse.kill)
        assert pool_with_string_reuse.creators[0].reuse == 'yes'

        pool_with_string_state = manager.get_pool(size=1, reuse=True, state='snapshot')  # E: [arg-type]
        shutdown.callback(pool_with_string_state.kill)
        assert pool_with_string_state.state == 'snapshot'

        with pytest.raises(TypeError):
            manager.get_pool(size='one', reuse=True)  # E: [arg-type]
        with pytest.raises(TypeError):
            manager.get_pool(size=1, reuse=True, infrastructure_retries='two')  # E: [arg-type]

    assert pool.killed
    assert pool_with_string_reuse.killed
    assert pool_with_string_state.killed
