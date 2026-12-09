import sys
from pathlib import Path
from queue import Empty, Queue
from shlex import join as shell_join
from typing import List

import pytest

from throng.abstracts.pool.pool import IsolatePool
from throng.extensions.local.manager import LocalManager


@pytest.mark.mypy_testing
def test_pool_contract(tmp_path: Path) -> None:
    """Check the pool's types and observe real worker outcomes for valid and invalid commands."""
    manager = LocalManager(tmp_path, None)
    pool: IsolatePool = manager.get_pool(size=1, reuse=True)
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
    finally:
        pool.kill()

    for future, count in ((single, 1), (series, 2)):
        assert future.done.is_set()
        assert future.exception is None
        assert [result.success for result in future.results] == [True] * count
    for future in (invalid_series, invalid_single):
        assert future.done.is_set()
        assert isinstance(future.exception, TypeError)
        assert future.results == []
