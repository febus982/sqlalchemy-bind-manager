import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind

from .helpers import TIMEOUT, count_items, create_item_table, new_uow, session_of

BLOCKS = 5


async def test_overlapping_tasks(file_bind, sync_async_cm_wrapper, sync_async_wrapper):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    barrier = asyncio.Barrier(BLOCKS)
    sessions = []

    async def block(number):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            sessions.append(session_of(active_uow))
            async with asyncio.timeout(TIMEOUT):
                await barrier.wait()
            # Write only when all the blocks are open
            await sync_async_wrapper(
                session_of(active_uow).execute(
                    text("INSERT INTO item (id) VALUES (:id)"), {"id": number}
                )
            )

    async with asyncio.timeout(TIMEOUT * 2):
        await asyncio.gather(*(block(number) for number in range(BLOCKS)))

    assert len({id(session) for session in sessions}) == BLOCKS
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == BLOCKS


async def test_overlapping_threads(
    file_bind, sync_async_cm_wrapper, sync_async_wrapper
):
    if isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only the synchronous class is used in threads")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    barrier = threading.Barrier(BLOCKS, timeout=TIMEOUT)
    sessions = []

    def block(number):
        with uow.transaction() as active_uow:
            sessions.append(session_of(active_uow))
            barrier.wait()
            # Write only when all the blocks are open
            session_of(active_uow).execute(
                text("INSERT INTO item (id) VALUES (:id)"), {"id": number}
            )

    with ThreadPoolExecutor(max_workers=BLOCKS) as executor:
        futures = [executor.submit(block, number) for number in range(BLOCKS)]
        for future in futures:
            future.result(timeout=TIMEOUT * 2)

    assert len({id(session) for session in sessions}) == BLOCKS
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == BLOCKS
