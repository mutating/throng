from typing import List, Protocol, Sequence, Type, Union

import pytest
from cantok import AbstractToken, DefaultToken

from throng import AbstractIsolate, AbstractManager
from throng.abstracts.pool.proxy_manager import ProxyManagerWithState
from throng.abstracts.pool.runner_protocol import CommandRunnerProtocol
from throng.abstracts.results import RunResultProtocol

__test__ = False  # Collected by pytest-mypy-testing.


@pytest.mark.mypy_testing
def test_pool_contract(manager: AbstractManager, isolate: AbstractIsolate, proxy: ProxyManagerWithState) -> None:
    """Check precise inferred pool and future types, argument types and runner compatibility."""
    pool = manager.get_pool(size=1, reuse=True, state=b'', infrastructure_retries=2)
    reveal_type(pool)  # R: throng.abstracts.pool.pool.IsolatePool
    future = pool.run('command')
    reveal_type(future)  # R: throng.abstracts.pool.future.Future
    reveal_type(pool.run(['first', 'second']))  # R: throng.abstracts.pool.future.Future
    reveal_type(future.series)  # R: Union[builtins.str, builtins.list[builtins.str]]
    reveal_type(future.results)  # R: builtins.list[throng.abstracts.results.RunResultProtocol]
    reveal_type(future.exception)  # R: Union[builtins.BaseException, None]
    reveal_type(future.done)  # R: builtins.bool

    invalid_commands: List[int] = [42]
    pool.run(invalid_commands)  # E: [arg-type]
    pool.run(42)  # E: [arg-type]
    manager.get_pool(size='one', reuse=True)  # E: [arg-type]
    manager.get_pool(size=1, reuse='yes')  # E: [arg-type]
    manager.get_pool(size=1, reuse=True, state='snapshot')  # E: [arg-type]
    manager.get_pool(size=1, reuse=True, infrastructure_retries='two')  # E: [arg-type]

    runners: Sequence[CommandRunnerProtocol] = [isolate, proxy]
    reveal_type(runners[0])  # R: throng.abstracts.pool.runner_protocol.CommandRunnerProtocol

    class RunnerWithoutChain(Protocol):
        def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> RunResultProtocol:  # noqa: B008
            ...

        def kill(self) -> None:
            ...

    incomplete: Sequence[RunnerWithoutChain] = [isolate]
    runners = incomplete  # E: [assignment]
