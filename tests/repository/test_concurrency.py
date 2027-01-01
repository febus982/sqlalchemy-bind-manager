"""
Concurrent calls on repositories built with a bind, on a SQLite file so that
the pool has several connections.
"""

import asyncio

import pytest

from sqlalchemy_bind_manager.exceptions import ConcurrentSessionError

from ..unit_of_work.core.helpers import TIMEOUT
from .test_streaming import AsyncBookRepository, async_bind  # noqa: F401


async def test_gathered_calls_run_in_transactions_of_their_own(async_bind):  # noqa: F811
    repo = AsyncBookRepository(bind=async_bind)
    books = await asyncio.gather(repo.get(1), repo.get(2))
    assert [book.id for book in books] == [1, 2]
    assert async_bind.engine.pool.checkedout() == 0


class GatheringRepository(AsyncBookRepository):
    async def get_both(self) -> list:
        return await asyncio.gather(self.get(1), self.get(2))


async def test_gathered_calls_in_a_method_are_refused(async_bind):  # noqa: F811
    repo = GatheringRepository(bind=async_bind)
    with pytest.raises(ConcurrentSessionError):
        await repo.get_both()
    # gather() doesn't cancel the first call: it ends, then closes the session
    async with asyncio.timeout(TIMEOUT):
        while async_bind.engine.pool.checkedout():
            await asyncio.sleep(0.01)
