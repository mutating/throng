
from typing import Optional

from throng.abstracts.results import RunResultProtocol


class ThrongError(Exception):
    ...  # pragma: no cover


class InfrastructureError(ThrongError):
    """
    An exception applies to situations where an isolate was previously created but was damaged or destroyed prematurely due to infrastructure issues.

    For example, if the computer where it was hosted lost power, or if the connection to it was lost.

    In such cases, it is recommended to recreate the isolate without expecting the data from the previous isolate to be preserved.
    """


class CannotCancelNonExistingIsolateError(ThrongError, RuntimeError):
    ...  # pragma: no cover


class CannotKillAgainError(ThrongError, RuntimeError):
    ...  # pragma: no cover


class NotSupportedCommandError(ThrongError, RuntimeError):
    ...  # pragma: no cover


class CannotInstallDependencyError(ThrongError, RuntimeError):
    def __init__(self, message: Optional[str] = None, result: Optional[RunResultProtocol] = None) -> None:
        if message is None:
            super().__init__()
        else:
            super().__init__(message)
        self.result = result


class PreparationCommandFailedError(ThrongError, RuntimeError):
    ...  # pragma: no cover


class InterruptedChainError(ThrongError, RuntimeError):
    ...  # pragma: no cover


class InterruptedInstallationError(ThrongError, RuntimeError):
    ...  # pragma: no cover


class ArgumentsRedefinitionError(ThrongError, RuntimeError):
    ...  # pragma: no cover


class NotSuccessfulRunError(ThrongError, RuntimeError):
    def __init__(self, message: str, result: RunResultProtocol) -> None:
        super().__init__(message)
        self.message = message
        self.result = result


class IsolatePoolKilledError(ThrongError):
    ...  # pragma: no cover


class FastExitError(ThrongError):
    ...  # pragma: no cover


class ArtefactSizeLimitError(ThrongError):
    ...  # pragma: no cover
