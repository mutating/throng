from dataclasses import dataclass
from typing import List, Optional

from throng.abstracts.results import RunResultProtocol


@dataclass
class Future:
    series: List[str]
    results: List[RunResultProtocol]
    exception: Optional[BaseException] = None
    done: bool = False
