#  Copyright (c) 2024 Federico Busetti <729029+febus982@users.noreply.github.com>
#
#  Permission is hereby granted, free of charge, to any person obtaining a
#  copy of this software and associated documentation files (the "Software"),
#  to deal in the Software without restriction, including without limitation
#  the rights to use, copy, modify, merge, publish, distribute, sublicense,
#  and/or sell copies of the Software, and to permit persons to whom the
#  Software is furnished to do so, subject to the following conditions:
#
#  The above copyright notice and this permission notice shall be included in
#  all copies or substantial portions of the Software.
#
#  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
#  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
#  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
#  THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
#  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
#  FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
#  DEALINGS IN THE SOFTWARE.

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
