import sys
from importlib import import_module
from subprocess import run

import pytest


@pytest.mark.parametrize(
    ('name', 'module'),
    [
        ('AbstractIsolate', 'throng.abstracts.abstract_isolate'),
        ('AbstractManager', 'throng.abstracts.abstract_manager'),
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

pool = throng.local('.').get_pool(size=1, reuse=True, state=b'')
try:
    assert isinstance(pool, import_module(pool_module).IsolatePool)
finally:
    pool.kill()
'''
    result = run([sys.executable, '-B', '-c', source, first_import], capture_output=True, text=True, timeout=10, check=False)

    assert result.returncode == 0, result.stderr
