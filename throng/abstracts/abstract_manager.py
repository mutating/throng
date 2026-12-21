from abc import ABC, abstractmethod
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, List, Optional, Type, Union

from cantok import AbstractToken, DefaultToken
from printo import describe_call, not_none

from throng.abstracts.abstract_isolate import AbstractIsolate
from throng.abstracts.results import RunResultProtocol
from throng.errors import (
    ArgumentsRedefinitionError,
    CannotCancelNonExistingIsolateError,
    InfrastructureError,
    InterruptedInstallationError,
    PreparationCommandFailedError,
)

if TYPE_CHECKING:
    from throng.abstracts.pool.pool import IsolatePool  # pragma: no cover


class ContextIsolateManager:
    manager: 'AbstractManager'
    isolate: Optional[AbstractIsolate]
    token: Optional[AbstractToken]
    state: Optional[bytes]

    def __init__(self, manager: 'AbstractManager') -> None:
        self.manager = manager
        self.isolate = None
        self.token = None
        self.state = None

    def __call__(self, token: AbstractToken = DefaultToken(), state: Optional[bytes] = None) -> 'ContextIsolateManager':  # noqa: B008
        if self.token is not None or self.state is not None:
            raise ArgumentsRedefinitionError('The token or the state were already defined earlier.')
        self.token = token
        self.state = state
        return self

    def __enter__(self) -> AbstractIsolate:
        state = self.state if self.state is not None else self.manager.read()
        if self.token is None:
            self.isolate = self.manager.get(state)
        else:
            self.isolate = self.manager.get(state, token=self.token)
        return self.isolate

    def __exit__(self, exc_type: Optional[Type[BaseException]], exc_value: Optional[BaseException], traceback: Optional[TracebackType]) -> None:
        if self.isolate is None:
            raise CannotCancelNonExistingIsolateError("You cannot exit the context manager if you haven't entered it yet.")
        self.isolate.kill()


class AbstractManager(ABC):
    path: Path

    def __init__(self, path: Union[str, Path], exclude: Optional[List[str]] = None, prepare: Optional[List[str]] = None, packages: Optional[List[str]] = None) -> None:
        self.path = Path(path) if isinstance(path, str) else path
        self.exclude = exclude
        self.prepare = prepare
        self.packages = packages

    def __repr__(self) -> str:
        return describe_call(type(self).__name__, [str(self.path)], {'exclude': self.exclude}, filters={'exclude': not_none})  # type: ignore[misc]

    @property
    def scope(self) -> ContextIsolateManager:
        return ContextIsolateManager(self)

    def run(self, command: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False, infrastructure_retries: int = 3, state: Optional[bytes] = None) -> RunResultProtocol:  # noqa: B008
        if infrastructure_retries < 0:
            raise ValueError(f'infrastructure_retries must be non-negative, got {infrastructure_retries!r}.')

        remaining_retries = infrastructure_retries

        while True:
            result: Optional[RunResultProtocol] = None
            try:
                with self.scope(token=token, state=state) as runner:
                    result = runner.run(command, token=token, exception=exception)
            except InfrastructureError:
                if result is not None:
                    return result
                if remaining_retries < 1:
                    raise
                remaining_retries -= 1
            else:
                return result

    def chain(self, *commands: str, token: AbstractToken = DefaultToken(), exception: Union[bool, BaseException, Type[BaseException]] = False, infrastructure_retries: int = 3, state: Optional[bytes] = None) -> List[RunResultProtocol]:  # noqa: B008
        if infrastructure_retries < 0:
            raise ValueError(f'infrastructure_retries must be non-negative, got {infrastructure_retries!r}.')

        remaining_retries = infrastructure_retries

        while True:
            results: Optional[List[RunResultProtocol]] = None
            try:
                with self.scope(token=token, state=state) as runner:
                    results = runner.chain(*commands, token=token, exception=exception)
            except InfrastructureError:
                if results is not None:
                    return results
                if remaining_retries < 1:
                    raise
                remaining_retries -= 1
            else:
                return results

    def get(self, state: bytes, token: AbstractToken = DefaultToken()) -> AbstractIsolate:  # noqa: B008
        isolate = self._get(state, token=token)

        if self.packages:
            try:
                isolate.install(*(self.packages), token=token)
            except BaseException as e:
                isolate.kill()
                if not isinstance(e, Exception):
                    raise
                raise InterruptedInstallationError(str(e) or 'Failed to install packages in the isolate.') from e

        if self.prepare:
            try:
                isolate.chain(*(self.prepare), exception=True, token=token)
            except BaseException as e:
                isolate.kill()
                if not isinstance(e, Exception):
                    raise
                raise PreparationCommandFailedError('Failed to execute the isolate preparation commands.') from e

        return isolate

    def pool(self, *, size: int, reuse: bool, state: Optional[bytes] = None, infrastructure_retries: int = 3, exit_fast_if_exception: Union[bool, Type[BaseException]] = True, indicate_fast_exit: Union[bool, Type[BaseException]] = True, original_exit_exception_wins: bool = True) -> 'IsolatePool':  # noqa: PLR0913
        from throng.abstracts.pool.pool import IsolatePool  # noqa: PLC0415

        return IsolatePool(
            manager=self,
            size=size,
            reuse=reuse,
            state=state,
            infrastructure_retries=infrastructure_retries,
            exit_fast_if_exception=exit_fast_if_exception,
            indicate_fast_exit=indicate_fast_exit,
            original_exit_exception_wins=original_exit_exception_wins,
        )

    @abstractmethod
    def _get(self, state: bytes, token: AbstractToken = DefaultToken()) -> AbstractIsolate:  # noqa: B008
        ...  # pragma: no cover

    @abstractmethod
    def read(self) -> bytes:
        ...  # pragma: no cover

    def get_python(self) -> Optional[str]:
        return None
