import ast
import sys
from importlib import import_module
from pathlib import Path
from subprocess import run

import pytest


@pytest.mark.parametrize(
    ('name', 'module'),
    [
        ('AbstractIsolate', 'throng.abstracts.abstract_isolate'),
        ('AbstractManager', 'throng.abstracts.abstract_manager'),
        ('ManagerFieldsProvider', 'throng.abstracts.abstract_isolate'),
        ('RunResultProtocol', 'throng.abstracts.results'),
        ('throng', 'throng.slots'),
        ('local', 'throng.extensions.plugins'),
        ('directories', 'throng.extensions.plugins'),
    ],
)
def test_public_exports_match_implementation(name, module):
    """Provide the canonical implementation through each public package export."""
    assert getattr(import_module('throng'), name) is getattr(
        import_module(module),
        name,
    )


def test_abstract_isolate_module_does_not_import_manager():
    """Keep the isolate module free of any manager import to avoid a cycle.

    abstract_manager imports abstract_isolate, so a reverse import would be
    circular. ManagerFieldsProvider lives in abstract_isolate precisely so the
    isolate depends on a narrow protocol instead of the manager class. The test
    parses the module source directly — not by importing it, because a stray
    manager import would make the package fail to import at all — and fails
    loudly if a manager import is ever re-added.
    """
    module_path = Path(__file__).resolve().parents[2] / 'throng' / 'abstracts' / 'abstract_isolate.py'
    tree = ast.parse(module_path.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert 'throng.abstracts.abstract_manager' not in imported


@pytest.mark.parametrize('first_import', ['throng', 'throng.abstracts.pool.pool'], ids=['package-first', 'pool-first'])
def test_pool_import_in_fresh_process(first_import):
    """Check both import orders and create a pool through the lazily loaded runtime class."""
    source = '''
import sys
from importlib import import_module

first_import = sys.argv[1]
pool_module = 'throng.abstracts.pool.pool'
import_module(first_import)
throng = import_module('throng')
if first_import == 'throng':
    assert pool_module not in sys.modules

pool = throng.local('.').pool(size=1, reuse=True, state=b'')
try:
    assert isinstance(pool, import_module(pool_module).IsolatePool)
finally:
    pool.kill()
'''
    result = run([sys.executable, '-B', '-c', source, first_import], capture_output=True, text=True, timeout=10, check=False)

    assert result.returncode == 0, result.stderr
