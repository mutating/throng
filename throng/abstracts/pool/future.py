from dataclasses import dataclass, field
from threading import Event
from typing import List, Optional, Type, Union

from throng.abstracts.results import RunResultProtocol


@dataclass
class Future:
    series: Union[str, List[str]]
    results: List[RunResultProtocol]
    exception: Optional[BaseException] = None
    done: Event = field(default_factory=Event)

    def wait(self, exception: Union[bool, BaseException, Type[BaseException]] = True) -> List[RunResultProtocol]:
        self.done.wait()
        error = self.exception

        if error is None or exception is False:
            return self.results

        if exception is True:
            raise error

        if isinstance(exception, BaseException):
            raise exception from error

        message = f'An error occurred while executing the command series {self.series!r}.'
        raise exception(message) from error
