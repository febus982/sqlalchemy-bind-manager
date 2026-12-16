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
import gc
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

import pytest
from sqlalchemy import func, select

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.async_ import AsyncUnitOfWork
from sqlalchemy_bind_manager._unit_of_work.sync import UnitOfWork
from sqlalchemy_bind_manager.exceptions import TransactionAlreadyActiveError

TIMEOUT = 5


def new_uow(bind):
    return (AsyncUnitOfWork if isinstance(bind, SQLAlchemyAsyncBind) else UnitOfWork)(
        [bind]
    )


@pytest.fixture
def count_rows(
    sa_bind, uow_class, model_class, sync_async_wrapper, sync_async_cm_wrapper
):
    async def count() -> int:
        async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as tx:
            return await sync_async_wrapper(
                tx.session.scalar(select(func.count()).select_from(model_class))
            )

    return count


@pytest.mark.parametrize("on_tx", [False, True], ids=["on_uow", "on_tx"])
async def test_nested_is_refused(
    on_tx, sa_bind, uow_class, model_class, count_rows, sync_async_cm_wrapper
):
    uow = uow_class([sa_bind])

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        tx.session.add(model_class(name="a"))
        with pytest.raises(TransactionAlreadyActiveError):
            async with sync_async_cm_wrapper((tx if on_tx else uow).transaction()):
                pass  # pragma: no cover

    assert await count_rows() == 1


async def test_after_exception(
    sa_bind, uow_class, model_class, count_rows, sync_async_cm_wrapper
):
    uow = uow_class([sa_bind])

    with pytest.raises(ValueError):
        async with sync_async_cm_wrapper(uow.transaction()):
            raise ValueError

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        tx.session.add(model_class(name="a"))

    assert await count_rows() == 1


async def test_after_refused_nesting(
    sa_bind, uow_class, model_class, count_rows, sync_async_cm_wrapper
):
    uow = uow_class([sa_bind])

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        # A refused attempt must not deactivate the outer transaction
        for _ in range(2):
            with pytest.raises(TransactionAlreadyActiveError):
                async with sync_async_cm_wrapper(tx.transaction()):
                    pass  # pragma: no cover

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        tx.session.add(model_class(name="a"))

    assert await count_rows() == 1


async def test_second_instance(file_bind, sync_async_cm_wrapper):
    async with sync_async_cm_wrapper(new_uow(file_bind).transaction()) as tx1:
        async with sync_async_cm_wrapper(new_uow(file_bind).transaction()) as tx2:
            assert tx2.session is not tx1.session


async def test_child_task(file_bind, sync_async_cm_wrapper):
    uow = new_uow(file_bind)

    async def child():
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            return tx.session

    async with sync_async_cm_wrapper(uow.transaction()) as parent:
        async with asyncio.timeout(TIMEOUT):
            child_session = await asyncio.create_task(child())
        assert child_session is not parent.session


async def test_other_thread_with_copied_context(file_bind, sync_async_cm_wrapper):
    uow = new_uow(file_bind)
    is_async = isinstance(file_bind, SQLAlchemyAsyncBind)

    async def nested_async():
        async with uow.transaction() as tx:
            return tx.session

    def nested_sync():
        with uow.transaction() as tx:
            return tx.session

    async with sync_async_cm_wrapper(uow.transaction()) as parent:
        # The marker of the parent is visible in the thread: only the owner differs
        context = copy_context()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                context.run,
                (lambda: asyncio.run(nested_async())) if is_async else nested_sync,
            )
            assert future.result(timeout=TIMEOUT) is not parent.session


async def test_reused_worker_thread(sa_bind, uow_class):
    uow = uow_class([sa_bind])
    is_async = isinstance(sa_bind, SQLAlchemyAsyncBind)

    async def block_async():
        async with uow.transaction():
            pass

    def block():
        if is_async:
            asyncio.run(block_async())
        else:
            with uow.transaction():
                pass

    # The thread keeps its context between calls
    with ThreadPoolExecutor(max_workers=1) as executor:
        for _ in range(2):
            executor.submit(block).result(timeout=TIMEOUT)


async def test_exit_in_another_context(sa_bind, uow_class):
    if isinstance(sa_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only the synchronous class can exit in another context")

    uow = uow_class([sa_bind])
    context = copy_context()

    block = uow.transaction()
    context.run(block.__enter__)
    block.__exit__(None, None, None)

    def open_another():
        with uow.transaction():
            pass

    # The context of the first block still holds its marker
    context.run(open_another)
    open_another()


async def test_no_session_is_retained(sa_bind, uow_class, sync_async_cm_wrapper):
    uow = uow_class([sa_bind])
    transactions = []
    sessions = []
    for _ in range(20):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            transactions.append(tx)
            sessions.append(weakref.ref(tx.session))

    gc.collect()

    assert len(transactions) == 20
    assert [session() for session in sessions] == [None] * 20
