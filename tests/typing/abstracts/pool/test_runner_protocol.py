import sys
from pathlib import Path
from shlex import join as shell_join
from typing import List, Protocol, Sequence, Type, Union

import pytest
from cantok import AbstractToken, DefaultToken

from throng.abstracts.pool.proxy_manager import ProxyManagerWithState
from throng.abstracts.pool.runner_protocol import CommandRunnerProtocol
from throng.abstracts.results import RunResultProtocol
from throng.extensions.directories.manager import DirectoriesManager
from throng.extensions.local.manager import LocalManager


@pytest.mark.mypy_testing
def test_command_runner_protocol(tmp_path: Path) -> None:
    """Run a chain through every runner implementation and type-check the protocol methods.

    The runners a pool hands out — a stable isolate, a fresh proxy, and a
    directories isolate — must all satisfy CommandRunnerProtocol, including the
    get_python() member the protocol gained; revealing and calling it here pins
    that member so removing it would break the diagnostic.
    """
    class RunnerWithoutChain(Protocol):
        def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> RunResultProtocol:  # noqa: B008
            ...

        def kill(self) -> None:
            ...

    manager = LocalManager(tmp_path, None)
    directories_manager = DirectoriesManager(tmp_path)
    snapshot = manager.read()
    proxy = ProxyManagerWithState(manager, snapshot)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])

    with manager.scope(state=snapshot) as isolate, directories_manager.scope(state=directories_manager.read()) as dir_isolate:
        runners: Sequence[CommandRunnerProtocol] = [isolate, proxy, dir_isolate]
        reveal_type(runners[0])  # R: throng.abstracts.pool.runner_protocol.CommandRunnerProtocol
        for runner in runners:
            reveal_type(runner.get_python())  # R: Union[builtins.str, None]
            assert runner.get_python() == sys.executable
            assert [result.success for result in runner.chain(command)] == [True]

        incomplete: Sequence[RunnerWithoutChain] = [isolate]
        runners = incomplete  # E: [assignment]
        assert runners[0] is isolate


@pytest.mark.mypy_testing
def test_command_runner_protocol_requires_get_python(tmp_path: Path) -> None:
    """Pin get_python() as a required member of the runner protocol.

    The protocol gained get_python(); dropping it again must not compile. A
    runner shape with run/chain/kill but without get_python is rejected here,
    so the diagnostic isolates the new member — something the existing negative
    (missing both chain and get_python at once) cannot do.
    """
    class RunnerWithoutGetPython(Protocol):
        def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> RunResultProtocol:  # noqa: B008
            ...

        def chain(self, *commands: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> List[RunResultProtocol]:  # noqa: B008
            ...

        def kill(self) -> None:
            ...

    manager = LocalManager(tmp_path, None)
    with manager.scope() as isolate:
        incomplete: Sequence[RunnerWithoutGetPython] = [isolate]
        runners: Sequence[CommandRunnerProtocol] = incomplete  # E: [assignment]
        assert runners[0] is isolate
