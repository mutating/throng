from typing import List, Optional, Protocol, Type, Union

from cantok import AbstractToken, DefaultToken

from throng.abstracts.results import RunResultProtocol


class CommandRunnerProtocol(Protocol):
    def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> RunResultProtocol:  # noqa: B008
        ...  # pragma: no cover

    def chain(self, *commands: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False) -> List[RunResultProtocol]:  # noqa: B008
        ...  # pragma: no cover

    def kill(self) -> None:
        ...  # pragma: no cover

    def get_python(self) -> Optional[str]:
        ...  # pragma: no cover
