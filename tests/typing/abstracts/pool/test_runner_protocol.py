import sys
from pathlib import Path
from shlex import join as shell_join
from typing import Protocol, Sequence, Type, Union

import pytest
from cantok import AbstractToken, DefaultToken

from throng.abstracts.pool.proxy_manager import ProxyManagerWithState
from throng.abstracts.pool.runner_protocol import CommandRunnerProtocol
from throng.abstracts.results import RunResultProtocol
from throng.extensions.local.manager import LocalManager


@pytest.mark.mypy_testing
def test_command_runner_protocol(tmp_path: Path) -> None:
    """Run a chain through both implementations and type-check the required protocol methods."""
    class RunnerWithoutChain(Protocol):
        def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> RunResultProtocol:  # noqa: B008
            ...

        def kill(self) -> None:
            ...

    manager = LocalManager(tmp_path, None)
    snapshot = manager.read()
    proxy = ProxyManagerWithState(manager, snapshot)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])

    with manager.scope(state=snapshot) as isolate:
        runners: Sequence[CommandRunnerProtocol] = [isolate, proxy]
        reveal_type(runners[0])  # R: throng.abstracts.pool.runner_protocol.CommandRunnerProtocol
        for runner in runners:
            assert [result.success for result in runner.chain(command)] == [True]

        incomplete: Sequence[RunnerWithoutChain] = [isolate]
        runners = incomplete  # E: [assignment]
        assert runners[0] is isolate
