from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError

import pytest
from full_match import match

from throng.abstracts.pool.future import Future
from throng.abstracts.results import SimpleRunResult
from throng.errors import FastExitError


@pytest.mark.parametrize('error', [None, RuntimeError('worker failed')], ids=['results', 'exception'])
def test_future_wait_blocks_until_its_event_is_set(error):
    """Wait for this task's event before reading the outcome published by another thread."""
    future = Future('pytest', [])
    other = Future('other command', [])
    result = SimpleRunResult(success=True, stdout='output')

    with ThreadPoolExecutor(max_workers=1) as executor:
        waiting = executor.submit(future.wait)
        try:
            other.done.set()
            assert not future.done.is_set()
            with pytest.raises(FutureTimeoutError):
                waiting.result(timeout=0.1)
            future.results = [result]
            future.exception = error
        finally:
            future.done.set()

        if error is None:
            assert waiting.result(timeout=5) == [result]
        else:
            with pytest.raises(RuntimeError, match=match('worker failed')) as caught:
                waiting.result(timeout=5)
            assert caught.value is error


@pytest.mark.parametrize(
    ('exception', 'failed'),
    [
        pytest.param(False, False, id='false-policy'),
        pytest.param(True, False, id='true-policy'),
        pytest.param(ValueError('replacement'), False, id='instance-policy'),
        pytest.param(ValueError, False, id='class-policy'),
        pytest.param(False, True, id='suppressed-error'),
    ],
)
def test_future_wait_returns_results(exception, failed):
    """Return accumulated results when there is no exception or propagation is disabled."""
    first = SimpleRunResult(success=True, returncode=0, stdout='output')
    second = SimpleRunResult(success=False, returncode=7, stderr='diagnostic')
    error = RuntimeError('worker failed') if failed else None
    future = Future(['first', 'second'], [first, second], exception=error)
    future.done.set()

    assert future.wait(exception=exception) == [first, second]
    assert future.exception is error


@pytest.mark.parametrize('error_type', [RuntimeError, SystemExit])
@pytest.mark.parametrize('options', [{}, {'exception': True}], ids=['default', 'explicit-true'])
def test_future_wait_raises_original_exception(error_type, options):
    """Raise the stored exception itself under both the default policy and explicit True."""
    error = error_type('worker failed')
    future = Future('pytest', [], exception=error)
    future.done.set()

    with pytest.raises(error_type, match=match('worker failed')) as caught:
        future.wait(**options)

    assert caught.value is error


@pytest.mark.parametrize(
    ('series', 'exception', 'message'),
    [
        pytest.param('pytest', ValueError('replacement'), 'replacement', id='exception-instance'),
        pytest.param(
            'pytest -q',
            ValueError,
            "An error occurred while executing the command series 'pytest -q'.",
            id='class-single-command',
        ),
        pytest.param(
            ['prepare', 'pytest -q'],
            OSError,
            "An error occurred while executing the command series ['prepare', 'pytest -q'].",
            id='class-command-series',
        ),
    ],
)
def test_future_wait_wraps_exception(series, exception, message):
    """Raise the chosen exception with the original failure as its cause and the expected text."""
    original = RuntimeError('worker failed')
    future = Future(series, [], exception=original)
    future.done.set()
    expected_type = type(exception) if isinstance(exception, BaseException) else exception

    with pytest.raises(expected_type, match=match(message)) as caught:
        future.wait(exception=exception)

    assert type(caught.value) is expected_type
    assert caught.value.__cause__ is original
    if isinstance(exception, BaseException):
        assert caught.value is exception


def test_future_wait_propagates_cancelled_task():
    """Expose a cancelled task through every Future.wait policy.

    A cancelled Future is completed with FastExitError, so the default policy
    must raise that exact object, exception=False must suppress it, and a
    caller-provided policy must wrap it without losing it as the cause.
    """
    error = FastExitError()
    future = Future('pytest', [], exception=error)
    future.done.set()

    with pytest.raises(FastExitError) as caught:
        future.wait()

    assert caught.value is error
    assert future.wait(exception=False) == []

    replacement = RuntimeError('replacement')
    with pytest.raises(RuntimeError, match=match('replacement')) as caught:
        future.wait(exception=replacement)

    assert caught.value is replacement
    assert caught.value.__cause__ is error

    with pytest.raises(RuntimeError, match=match("An error occurred while executing the command series 'pytest'.")) as caught:
        future.wait(exception=RuntimeError)

    assert caught.value.__cause__ is error
