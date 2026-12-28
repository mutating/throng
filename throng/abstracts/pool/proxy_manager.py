from typing import List, Optional, Type, Union

from cantok import AbstractToken, DefaultToken

from throng.abstracts.abstract_isolate import AbstractIsolate
from throng.abstracts.abstract_manager import AbstractManager
from throng.abstracts.results import RunResultProtocol


class ProxyManagerWithState(AbstractManager):
    def __init__(self, manager: 'AbstractManager', state: bytes) -> None:
        self.manager = manager
        self.state = state

    def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False, infrastructure_retries: int = 0, state: Optional[bytes] = None) -> RunResultProtocol:  # noqa: B008
        return self.manager.run(
            command,
            token=token,
            exception=exception,
            infrastructure_retries=infrastructure_retries,
            state=self.state if state is None else state,
        )

    def chain(self, *commands: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False, infrastructure_retries: int = 0, state: Optional[bytes] = None) -> List[RunResultProtocol]:  # noqa: B008
        return self.manager.chain(
            *commands,
            token=token,
            exception=exception,
            infrastructure_retries=infrastructure_retries,
            state=self.state if state is None else state,
        )

    def get(self, state: bytes, token: AbstractToken = DefaultToken()) -> AbstractIsolate:  # noqa: B008
        return self.manager.get(state, token=token)

    def _get(self, state: bytes, token: AbstractToken = DefaultToken()) -> AbstractIsolate:  # noqa: B008
        raise NotImplementedError('Use get() to create an isolate through the proxy manager.')  # pragma: no cover

    def read(self) -> bytes:
        return self.state

    def kill(self) -> None:
        ...

    def get_python(self) -> Optional[str]:
        return self.manager.get_python()
