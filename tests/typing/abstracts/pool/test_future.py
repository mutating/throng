import pytest

from throng.abstracts.pool.future import Future


@pytest.mark.mypy_testing
def test_future_field_types() -> None:
    """Check the declared field types and initial values of a pending task."""
    future = Future('command', [])

    reveal_type(future.series)  # R: Union[builtins.str, builtins.list[builtins.str]]
    reveal_type(future.results)  # R: builtins.list[throng.abstracts.results.RunResultProtocol]
    reveal_type(future.exception)  # R: Union[builtins.BaseException, None]
    reveal_type(future.done)  # R: builtins.bool

    assert future.series == 'command'
    assert future.results == []
    assert future.exception is None
    assert future.done is False
