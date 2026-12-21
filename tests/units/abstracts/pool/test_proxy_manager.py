import sys
from pathlib import Path
from shlex import join as shell_join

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


@pytest.mark.parametrize('wrapped', ['local', 'directories', 'custom'])
def test_proxy_get_python_is_none_without_delegation(tmp_path, wrapped):
    """Keep the proxy silent about the Python path even when the wrapped manager declares one.

    The proxy is an internal pool wrapper rather than a user-facing plugin
    manager, so get_python() must stay None instead of forwarding the
    declaration. The wrapped manager is checked first to prove the proxy
    neither changes nor consumes the original declaration.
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
    else:
        manager = LocalManager(tmp_path, None) if wrapped == 'local' else DirectoriesManager(tmp_path)
        expected = sys.executable
    proxy = ProxyManagerWithState(manager, b'saved')

    assert manager.get_python() == expected
    assert proxy.get_python() is None
