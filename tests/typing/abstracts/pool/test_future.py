import pytest

from throng.abstracts.pool.future import Future


@pytest.mark.mypy_testing
def test_future_types() -> None:
    """Check the field types and wait signature using a pending task that then completes.

    Setting the event lets pytest execute the wait calls. A completed task with no
    error returns its results even when the exception policy is statically invalid.
    """
    future = Future('command', [])

    reveal_type(future.series)  # R: Union[builtins.str, builtins.list[builtins.str]]
    reveal_type(future.results)  # R: builtins.list[throng.abstracts.results.RunResultProtocol]
    reveal_type(future.exception)  # R: Union[builtins.BaseException, None]
    reveal_type(future.done)  # R: threading.Event

    assert future.series == 'command'
    assert future.results == []
    assert future.exception is None
    assert not future.done.is_set()

    future.done.set()
    results = future.wait()
    reveal_type(results)  # R: builtins.list[throng.abstracts.results.RunResultProtocol]
    assert results == []
    assert future.wait(exception=False) == []
    assert future.wait(exception=True) == []
    assert future.wait(exception=RuntimeError('replacement')) == []
    assert future.wait(exception=RuntimeError) == []
    assert future.wait(exception='invalid') == []  # E: [arg-type]
