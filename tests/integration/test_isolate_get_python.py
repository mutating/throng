import shlex
import sys
from pathlib import Path
from threading import Lock
from uuid import uuid4

import pytest

from throng import AbstractManager, throng
from throng.abstracts.abstract_isolate import AbstractIsolate
from throng.abstracts.meta import Benchmarks, IsolateResourcesDescription
from throng.abstracts.results import SimpleRunResult


@pytest.mark.parametrize('form', ['bare', 'called'])
def test_readme_scope_example_repeats_manager_declaration(tmp_path, builtin_plugin_name, form):
    """Reproduce the README example: a scoped isolate repeats the manager's declaration.

    The README documents taking a manager from the registry and asking a scoped
    isolate for its Python; this runs that exact path for both plugins and both
    scope spellings, and checks the declaration outlives the isolate.
    """
    manager = throng(tmp_path)[builtin_plugin_name]
    assert manager.get_python() == sys.executable

    context = manager.scope if form == 'bare' else manager.scope()
    with context as isolate:
        assert isolate.get_python() == manager.get_python() == sys.executable
        assert isolate.manager is manager
        isolate_path = isolate.path

    assert manager.get_python() == sys.executable
    if builtin_plugin_name == 'directories':
        assert not isolate_path.exists()


def test_declared_python_executes_real_commands_in_both_modes(tmp_path, builtin_plugin_name):
    """Execute real commands with the Python the isolate reports.

    The declaration is only meaningful if it names an interpreter that can
    actually run commands, so this builds the open-mode commands from the
    isolate's own get_python() — the delegation added by the wiring change —
    and runs them, then repeats through the closed manager.run path, for each
    plugin, checking the marker output and the working directory.
    """
    def python_command(source, python):
        return shlex.join([python, '-c', source])

    manager = throng(tmp_path)[builtin_plugin_name]
    state = manager.read()
    isolate = manager.get(state)
    try:
        declared = isolate.get_python()
        assert declared == sys.executable
        result = isolate.run(python_command("print('marker')", declared))
        assert result.success
        assert result.stdout == 'marker\n'
        if builtin_plugin_name == 'directories':
            cwd = isolate.run(python_command('import os; print(os.getcwd())', declared))
            assert Path(cwd.stdout.strip()).resolve() == isolate.path.resolve()
    finally:
        isolate.kill()

    closed = manager.run(python_command("print('marker')", manager.get_python()))
    assert closed.success
    assert closed.stdout == 'marker\n'


def test_get_python_stays_stable_across_real_lifecycle(tmp_path, builtin_plugin_name):
    """Keep the declaration and identity stable across real run, chain and kill.

    The delegation is per-call, so executing commands, failing a chain and even
    destroying the isolate must not shift the manager binding or the reported
    declaration — the regression a keyword-only injection could introduce.
    """
    def python_command(source):
        return shlex.join([Path(sys.executable).as_posix(), '-c', source])

    manager = throng(tmp_path)[builtin_plugin_name]
    declaration = manager.get_python()
    state = manager.read()
    isolate = manager.get(state)
    identifier = isolate.get_id()
    try:
        ok = python_command("print('ok')")
        assert isolate.run(ok).success
        assert isolate.get_python() == declaration
        assert isolate.get_id() == identifier
        assert isolate.manager is manager

        failing = python_command('raise SystemExit(7)')
        results = isolate.chain(ok, failing, exception=False)
        assert [result.success for result in results] == [True, False]
        assert results[-1].returncode == 7
        assert isolate.get_python() == declaration
        assert isolate.get_id() == identifier
    finally:
        isolate.kill()
    assert manager.get_python() == declaration


def test_silent_plugin_isolate_reports_no_declaration_end_to_end(tmp_path):
    """Propagate a silent custom plugin's None through a real wired isolate.

    A plugin that declares no Python must yield None end-to-end — a custom
    manager, a real isolate wired to it, a command through the scope context —
    with the isolate keeping the manager by identity, proving the wiring never
    invents a placeholder path.
    """
    class SilentIsolate(AbstractIsolate):
        def __init__(self, lock, path, manager):
            self.manager = manager
            self.lock = lock
            self.path = path
            self.id = uuid4().hex

        def _run(self, command, token=None):  # noqa: ARG002
            return SimpleRunResult(command != 'fail')

        def read(self):
            return b''

        def kill(self):
            pass

        def install(self, *_dependencies):
            pass

        def get_benchmarks(self):
            return Benchmarks(None, None)

        def get_resources_description(self):
            return IsolateResourcesDescription(shared=False, shared_with=None, internet=False)

        def get_id(self):
            return self.id

    class SilentManager(AbstractManager):
        def __init__(self, path, exclude=None, prepare=None, packages=None):
            super().__init__(path, exclude, prepare, packages)
            self.lock = Lock()

        def _get(self, state, token=None):  # noqa: ARG002
            return SilentIsolate(self.lock, self.path, self)

        def read(self):
            return b''

    manager = SilentManager(tmp_path)
    assert manager.get_python() is None
    with manager.scope() as isolate:
        assert isolate.run('anything').success
        assert isolate.get_python() is None
        assert isolate.manager is manager
