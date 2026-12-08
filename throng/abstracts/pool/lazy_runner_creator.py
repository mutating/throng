from typing import Optional

from throng.abstracts.abstract_manager import AbstractManager
from throng.abstracts.pool.proxy_manager import ProxyManagerWithState
from throng.abstracts.pool.runner_protocol import CommandRunnerProtocol


class LazyCommandRunnerCreator:
    def __init__(self, manager: 'AbstractManager', state: bytes, reuse: bool) -> None:
        self.manager = manager
        self.state = state
        self.reuse = reuse
        self.isolate: Optional[CommandRunnerProtocol] = None

    def get_runner(self) -> CommandRunnerProtocol:
        if self.reuse:
            return self.get_stable_isolate()
        return ProxyManagerWithState(self.manager, self.state)

    def get_stable_isolate(self) -> CommandRunnerProtocol:
        if self.isolate is not None:
            return self.isolate

        self.isolate = self.manager.get(self.state)
        return self.isolate

    def reset(self) -> Optional[Exception]:
        if self.reuse and self.isolate is not None:
            isolate = self.isolate
            self.isolate = None
            try:
                isolate.kill()
            except Exception as error:  # noqa: BLE001
                return error

        return None
