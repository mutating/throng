import sys
from pathlib import Path

import pytest

from throng import ManagerFieldsProvider as RootProvider
from throng.abstracts.abstract_isolate import ManagerFieldsProvider as ModuleProvider
from throng.extensions.local.manager import LocalManager


@pytest.mark.mypy_testing
def test_root_reexport_resolves_to_module_protocol(tmp_path: Path) -> None:
    """Pin that the package-root export is the very protocol mypy sees in its module.

    throng re-exports ManagerFieldsProvider, and a broken re-export would only
    surface statically: cross-assigning the root and module names must type-check
    and reveal the same declaration type. The runtime identity of the two names
    is asserted too, though the unit suite already covers it.
    """
    root: RootProvider = LocalManager(tmp_path, None)
    module: ModuleProvider = root
    reveal_type(root.get_python())  # R: Union[builtins.str, None]
    reveal_type(module.get_python())  # R: Union[builtins.str, None]
    assert root.get_python() == sys.executable
    assert RootProvider is ModuleProvider
