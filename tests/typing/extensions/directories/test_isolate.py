import sys
from pathlib import Path
from typing import List

import pytest

from throng.extensions.directories.isolate import DirectoriesIsolate
from throng.extensions.directories.manager import DirectoriesManager


@pytest.mark.mypy_testing
def test_directories_isolate_reports_manager_fields(tmp_path: Path) -> None:
    """Type the directories isolate's manager attribute and declaration accessor.

    The positive type-checking suite constructs only LocalIsolate; this pins
    that DirectoriesIsolate carries the same protocol-typed manager and
    Optional[str] declaration. The constructor still demands the manager
    keyword, so omitting it is both a mypy call-arg error and a runtime
    TypeError; that failed construction leaves a half-built instance whose
    destructor prints an ignored AttributeError, which is captured and swallowed
    here so the test stays quiet.
    """
    manager = DirectoriesManager(tmp_path)
    snapshot = manager.read()
    isolate = DirectoriesIsolate(snapshot, None, manager=manager)
    reveal_type(isolate.manager)  # R: throng.abstracts.abstract_isolate.ManagerFieldsProvider
    reveal_type(isolate.get_python())  # R: Union[builtins.str, None]
    assert isolate.get_python() == sys.executable

    ignored: List[object] = []
    original_hook = sys.unraisablehook
    sys.unraisablehook = ignored.append
    try:
        with pytest.raises(TypeError, match='missing 1 required keyword-only argument'):
            DirectoriesIsolate(snapshot, None)  # E: [call-arg]
    finally:
        sys.unraisablehook = original_hook

    isolate.kill()
