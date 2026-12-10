import sys
from pathlib import Path
from queue import Empty, Queue
from shlex import join as shell_join
from typing import List, Type, Union

import pytest
from typing_extensions import assert_type

from throng.abstracts.pool.pool import IsolatePool
from throng.extensions.local.manager import LocalManager


@pytest.mark.mypy_testing
def test_pool_contract(tmp_path: Path) -> None:
    """Check types and runtime outcomes for pool submissions and context entry."""
    manager = LocalManager(tmp_path, None)
    pool: IsolatePool = manager.pool(size=1, reuse=True)
    command = shell_join([Path(sys.executable).as_posix(), '-c', 'pass'])
    invalid_commands: List[int] = [42]

    try:
        reveal_type(pool.manager)  # R: throng.abstracts.abstract_manager.AbstractManager
        reveal_type(pool.manager.read())  # R: builtins.bytes
        reveal_type(pool.queue)  # R: queue.Queue[throng.abstracts.pool.future.Future]
        assert pool.manager is manager
        assert pool.manager.read() == b''
        assert isinstance(pool.queue, Queue)
        with pytest.raises(Empty):
            reveal_type(pool.queue.get_nowait())  # R: throng.abstracts.pool.future.Future

        single = pool.run(command)
        series = pool.run([command, command])
        reveal_type(single)  # R: throng.abstracts.pool.future.Future
        reveal_type(series)  # R: throng.abstracts.pool.future.Future
        invalid_series = pool.run(invalid_commands)  # E: [arg-type]
        invalid_single = pool.run(42)  # E: [arg-type]

        from_list = pool.run_many([command, [command, command]])
        from_generator = pool.run_many(job for job in (command, [command, command]))
        reveal_type(from_list)  # R: typing.Iterator[builtins.list[throng.abstracts.results.RunResultProtocol]]
        reveal_type(from_generator)  # R: typing.Iterator[builtins.list[throng.abstracts.results.RunResultProtocol]]
        for batch in (from_list, from_generator):
            assert [[result.success for result in group] for group in batch] == [[True], [True, True]]

        with pytest.raises(TypeError):
            next(pool.run_many(invalid_commands))  # E: [arg-type]

        policies: List[Union[bool, BaseException, Type[BaseException]]] = [
            True, False, ValueError, ValueError(), SystemExit, SystemExit(),
        ]
        for policy in policies:
            assert [result.success for result in next(pool.run_many([command], exception=policy))] == [True]

        assert [result.success for result in next(pool.run_many([command], exception='invalid'))] == [True]  # E: [arg-type]
        with pytest.raises(TypeError):
            pool.run_many([command], False)  # E: [misc]

        with pool as entered:
            reveal_type(entered)  # R: throng.abstracts.pool.pool.IsolatePool
            assert entered is pool
    finally:
        if not pool.killed:
            pool.kill()

    for future, count in ((single, 1), (series, 2)):
        assert future.done.is_set()
        assert future.exception is None
        assert [result.success for result in future.results] == [True] * count
    for future in (invalid_series, invalid_single):
        assert future.done.is_set()
        assert isinstance(future.exception, TypeError)
        assert future.results == []


@pytest.mark.mypy_testing
def test_pool_fast_exit_contract(tmp_path: Path) -> None:
    """Check the types of the fast-exit settings and the boolean kill result."""
    manager = LocalManager(tmp_path, None)
    pool: IsolatePool = manager.pool(
        size=1,
        reuse=True,
        exit_fast_if_exception=ValueError,
        indicate_fast_exit=RuntimeError,
    )

    try:
        assert_type(pool.exit_fast_if_exception, Union[bool, Type[BaseException]])
        assert_type(pool.exit_fast_if_exception, bool)  # E: [assert-type]
        assert_type(pool.indicate_fast_exit, Union[bool, Type[BaseException]])
        assert_type(pool.indicate_fast_exit, bool)  # E: [assert-type]
        result = pool.kill(fast=True)
        reveal_type(result)  # R: builtins.bool
        assert result is False
    finally:
        if not pool.killed:
            pool.kill()
