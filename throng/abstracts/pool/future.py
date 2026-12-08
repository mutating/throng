from dataclasses import dataclass
from typing import List, Optional, Union

from throng.abstracts.results import RunResultProtocol


@dataclass
class Future:
    series: Union[str, List[str]]
    results: List[RunResultProtocol]
    exception: Optional[BaseException] = None
    done: bool = False
