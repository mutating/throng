import sys
from pathlib import Path
from shlex import join as shell_join
from unittest.mock import Mock

import pytest
from cantok import DefaultToken, SimpleToken
from full_match import match

from throng.abstracts.abstract_manager import AbstractManager
from throng.abstracts.pool.proxy_manager import ProxyManagerWithState
from throng.extensions.directories.manager import DirectoriesManager
from throng.extensions.local.manager import LocalManager


@pytest.mark.parametrize(('method', 'labels'), [('run', ('work',)), ('chain', ('first', 'second'))])
def test_proxy_forwards_explicit_overrides(monkeypatch, tmp_path, method, labels):
    """Run real commands through the wrapped method with the caller's explicit options."""
    manager = LocalManager(tmp_path, None)
    proxy = ProxyManagerWithState(manager, b'saved')
    token, policy = SimpleToken(), OSError('command policy')
    commands = tuple(shell_join([Path(sys.executable).as_posix(), '-c', f'print({label!r})']) for label in labels)
    original = getattr(manager, method)
    calls, outcomes = [], []

    def execute(*commands, **options):
        calls.append((commands, options))
        result = original(*commands, **options)
        outcomes.append(result)
        return result

    monkeypatch.setattr(manager, method, execute)
    result = getattr(proxy, method)(*commands, token=token, exception=policy, infrastructure_retries=2, state=b'')

    assert len(outcomes) == 1
    assert result is outcomes[0]
    assert calls == [(commands, {'token': token, 'exception': policy, 'infrastructure_retries': 2, 'state': b''})]
    assert calls[0][1]['token'] is token
    assert calls[0][1]['exception'] is policy
    results = [result] if method == 'run' else result
    assert [output.stdout for output in results] == [f'{label}\n' for label in labels]
    assert all(output.success for output in results)


@pytest.mark.parametrize('state', [None, b''], ids=['saved-snapshot', 'explicit-empty-snapshot'])
def test_proxy_scope_delegates_to_wrapped_manager(monkeypatch, tmp_path, state):
    """Open the wrapped manager's real isolate from the saved or explicit snapshot."""
    value = tmp_path / 'value'
    value.write_text('saved')
    manager = DirectoriesManager(tmp_path) if state is None else LocalManager(tmp_path, None)
    saved = manager.read() if state is None else b'saved'
    proxy = ProxyManagerWithState(manager, saved)
    value.write_text('source was changed')
    token = SimpleToken()
    original_get = manager.get
    opened, closed = [], []

    def get(snapshot, **options):
        isolate = original_get(snapshot, **options)
        opened.append((isolate, snapshot, options['token']))
        close = isolate.kill

        def close_isolate():
            close()
            closed.append(isolate)

        monkeypatch.setattr(isolate, 'kill', close_isolate)
        return isolate

    monkeypatch.setattr(manager, 'get', get)
    with proxy.scope(token=token, state=state) as isolate:
        code = "from pathlib import Path; print(Path('value').read_text())"
        command = shell_join([Path(sys.executable).as_posix(), '-c', code])
        result = isolate.run(command)
        assert result.success
        assert result.stdout == ('saved\n' if state is None else 'source was changed\n')
    proxy.kill()

    assert opened == [(isolate, saved if state is None else state, token)]
    assert opened[0][2] is token
    assert closed == [isolate]
    if state is None:
        assert not isolate.path.exists()


def test_proxy_get_hook_rejects_direct_use(tmp_path):
    """Fail explicitly if the proxy's unused creation hook is called directly."""
    manager = LocalManager(tmp_path, None)
    proxy = ProxyManagerWithState(manager, b'saved')

    with pytest.raises(NotImplementedError, match=match('Use get() to create an isolate through the proxy manager.')):
        proxy._get(b'saved')


@pytest.mark.parametrize('wrapped', ['local', 'directories', 'custom', 'silent'])
def test_proxy_get_python_delegates_to_wrapped_manager(tmp_path, wrapped):
    """Forward the wrapped manager's Python declaration without changing or consuming it.

    The runner contract exposed by the pool includes get_python(), so a
    non-reuse pool backed by this proxy must report the same declaration as
    the wrapped manager instead of a silent None. A manager without the
    declaration must stay None through the proxy instead of being filled with
    a placeholder. The wrapped manager is checked before and after the proxy
    call to prove the proxy neither changes nor consumes the declaration.
    """
    if wrapped == 'custom':
        class DeclaringManager(AbstractManager):
            def _get(self, state, token=DefaultToken()):  # noqa: B008
                raise NotImplementedError

            def read(self):
                return b''

            def get_python(self) -> str:
                return '/opt/custom/python'

        manager = DeclaringManager(tmp_path, None)
        expected = '/opt/custom/python'
    elif wrapped == 'silent':
        class SilentManager(AbstractManager):
            def _get(self, state, token=DefaultToken()):  # noqa: B008
                raise NotImplementedError

            def read(self):
                return b''

        manager = SilentManager(tmp_path, None)
        expected = None
    else:
        manager = LocalManager(tmp_path, None) if wrapped == 'local' else DirectoriesManager(tmp_path)
        expected = sys.executable
    proxy = ProxyManagerWithState(manager, b'saved')

    assert manager.get_python() == expected
    assert proxy.get_python() == expected
    assert manager.get_python() == expected


def test_proxy_get_python_follows_the_manager():
    """Forward every call to the wrapped manager instead of caching the first answer.

    All the other proxy cases answer a constant, so a proxy that cached the
    declaration at construction or at the first call would pass them. A
    manager with a mutable answer exposes the cache: the proxy must follow
    the change, and every proxy query must reach the wrapped manager
    exactly once.
    """
    class MutableManager(AbstractManager):
        def _get(self, state, token=DefaultToken()):  # noqa: B008
            raise NotImplementedError

        def read(self):
            return b''

        def get_python(self):
            self.declaration_calls += 1
            return self.declaration

    manager = MutableManager(Path(), None)
    manager.declaration = '/first/python'
    manager.declaration_calls = 0
    proxy = ProxyManagerWithState(manager, b'saved')

    assert proxy.get_python() == '/first/python'

    manager.declaration = '/second/python'
    assert proxy.get_python() == '/second/python'

    assert manager.declaration_calls == 2


def test_proxy_get_python_is_clean_passthrough(tmp_path, monkeypatch):
    """Answer get_python() without touching the state or the manager's other channels.

    The delegation is one forwarded call: it must not read the wrapped state,
    create isolates, touch the filesystem, or consume the proxy's own state.
    Every channel is blocked with an AssertionError so any reach for it fails
    the test instead of silently answering, and the proxy's forbidden
    creation hook must stay forbidden.
    """
    manager = LocalManager(tmp_path, None)
    state = b'saved'
    proxy = ProxyManagerWithState(manager, state)
    read = Mock(side_effect=AssertionError('proxy delegation must not read the state.'))
    create = Mock(side_effect=AssertionError('proxy delegation must not create isolates.'))
    monkeypatch.setattr(manager, 'read', read)
    monkeypatch.setattr(manager, '_get', create)
    operations = {
        name: Mock(side_effect=AssertionError(f'Unexpected filesystem access: {name}'))
        for name in ('builtins.open', 'io.open', 'os.scandir', 'os.listdir')
    }
    with monkeypatch.context() as patcher:
        for name, spy in operations.items():
            patcher.setattr(name, spy)
        assert proxy.get_python() == sys.executable
        assert proxy.read() is state
    read.assert_not_called()
    create.assert_not_called()
    for spy in operations.values():
        spy.assert_not_called()

    with pytest.raises(NotImplementedError, match=match('Use get() to create an isolate through the proxy manager.')):
        proxy._get(b'x')
