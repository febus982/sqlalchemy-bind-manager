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

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.guard import OperationGuard
from sqlalchemy_bind_manager.exceptions import (
    ConcurrentSessionError,
    NoActiveTransactionError,
)

from .helpers import (
    TIMEOUT,
    count_items,
    create_item_table,
    new_uow,
    slow_query,
)

INSERT = text("INSERT INTO item (id) VALUES (1)")
NOTE = "Ending the session also failed: RuntimeError('cleanup')"


@pytest.fixture
def uow(sa_bind, uow_class):
    return uow_class([sa_bind])


@pytest.fixture
def pool(file_bind):
    engine = file_bind.engine
    return (
        engine.sync_engine.pool
        if isinstance(file_bind, SQLAlchemyAsyncBind)
        else engine.pool
    )


@pytest.fixture
def invalidated(pool) -> list:
    """The connections invalidated in the pool of `file_bind`."""
    connections: list = []
    event.listen(pool, "invalidate", lambda *args: connections.append(args))
    return connections


def _patch_close(monkeypatch, bind) -> None:
    """Makes `close()` of the session class of `bind` fail, after it ran."""
    is_async = isinstance(bind, SQLAlchemyAsyncBind)
    cls = AsyncSession if is_async else Session
    original = cls.close

    if is_async:

        async def patched(self):
            await original(self)
            raise RuntimeError("cleanup")

    else:

        def patched(self):
            original(self)
            raise RuntimeError("cleanup")

    monkeypatch.setattr(cls, "close", patched)


async def test_second_owner_is_refused(uow, hold_operation, sync_async_cm_wrapper):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await hold_operation(tx)
            async with sync_async_cm_wrapper(tx._operation()):
                pass  # pragma: no cover


async def test_operations_are_reentrant(uow, sync_async_cm_wrapper):
    async def child(tx):
        async with sync_async_cm_wrapper(tx._operation()):
            pass  # pragma: no cover

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        async with sync_async_cm_wrapper(tx._operation()):
            async with sync_async_cm_wrapper(tx._operation()):
                pass
            # Leaving the inner operation must not release the outer one
            with pytest.raises(ConcurrentSessionError):
                await asyncio.create_task(child(tx))


async def test_sequential_children(uow, sync_async_cm_wrapper):
    async def child(tx):
        async with sync_async_cm_wrapper(tx._operation()):
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        await asyncio.create_task(child(tx))
        await asyncio.create_task(child(tx))
        async with sync_async_cm_wrapper(tx._operation()):
            pass


async def test_failed_operation_releases_the_guard(uow, sync_async_cm_wrapper):
    async def child(tx):
        async with sync_async_cm_wrapper(tx._operation()):
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        with pytest.raises(ValueError):
            async with sync_async_cm_wrapper(tx._operation()):
                raise ValueError
        await asyncio.create_task(child(tx))


async def test_cancelled_operation_releases_the_guard(uow, sync_async_cm_wrapper):
    started = asyncio.Event()

    async def child(tx):
        async with sync_async_cm_wrapper(tx._operation()):
            started.set()
            await asyncio.Event().wait()

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        task = asyncio.create_task(child(tx))
        async with asyncio.timeout(TIMEOUT):
            await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with sync_async_cm_wrapper(tx._operation()):
            pass


async def test_refused_without_a_transaction(uow, sync_async_cm_wrapper):
    with pytest.raises(NoActiveTransactionError):
        async with sync_async_cm_wrapper(uow._operation()):
            pass  # pragma: no cover
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        pass
    with pytest.raises(NoActiveTransactionError):
        async with sync_async_cm_wrapper(tx._operation()):
            pass  # pragma: no cover


async def test_close_records_a_running_operation(
    uow, hold_operation, sync_async_cm_wrapper
):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await hold_operation(tx)
    assert tx._guard.in_use


async def test_close_records_no_running_operation(uow, sync_async_cm_wrapper):
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        async with sync_async_cm_wrapper(tx._operation()):
            pass
    assert not tx._guard.in_use


def test_leave_tells_only_the_last_operation_of_an_ended_block_to_close():
    guard = OperationGuard()
    guard.enter()
    guard.enter()
    assert not guard.leave()
    other = threading.Thread(target=guard.close)
    other.start()
    other.join(TIMEOUT)
    assert guard.in_use
    assert guard.leave()


def test_leave_does_not_close_when_the_owner_ended_the_block():
    guard = OperationGuard()
    guard.enter()
    guard.close()
    assert not guard.in_use
    assert not guard.leave()


def test_closed_guard_refuses_operations():
    guard = OperationGuard()
    guard.close()
    with pytest.raises(NoActiveTransactionError):
        guard.enter()


def test_leaving_an_operation_while_the_lock_is_held_by_the_same_thread():
    # Allocating the error can finalise an abandoned generator suspended in
    # an operation of this guard, which leaves it while the lock is held.
    guard = OperationGuard()

    def leave_with_the_lock_held() -> None:
        guard.enter()
        with guard._lock:
            guard.leave()

    thread = threading.Thread(target=leave_with_the_lock_held, daemon=True)
    thread.start()
    thread.join(TIMEOUT)
    assert not thread.is_alive()


async def test_clean_exit_while_in_use(
    uow, model_class, hold_operation, recorder, calls, sync_async_cm_wrapper
):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            tx.session.add(model_class(name="a"))
            tx.after_commit(recorder("hook"))
            await hold_operation(tx)

    assert calls == []


async def test_in_use_rolls_back(
    file_bind,
    pool,
    invalidated,
    hold_operation,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await sync_async_wrapper(tx.session.execute(INSERT))
            await hold_operation(tx)

    # The block does not touch the connection of the running operation
    assert pool.checkedout() == 1
    await hold_operation.release()
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0
    assert invalidated == []


async def test_failing_block_keeps_its_exception(
    file_bind,
    pool,
    invalidated,
    hold_operation,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    error = ValueError("block")

    with pytest.raises(ValueError) as raised:
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await sync_async_wrapper(tx.session.execute(INSERT))
            await hold_operation(tx)
            raise error

    assert raised.value is error
    assert pool.checkedout() == 1
    await hold_operation.release()
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0
    assert invalidated == []


async def test_read_only_exit_while_in_use(uow, hold_operation, sync_async_cm_wrapper):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction(read_only=True)) as tx:
            await hold_operation(tx)


async def test_first_statement_in_the_operation(
    file_bind,
    pool,
    hold_operation,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            session = tx.session

            async def insert() -> None:
                await sync_async_wrapper(session.execute(INSERT))

            await hold_operation(tx, insert)

    await hold_operation.release()
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


async def test_open_savepoint_while_in_use(
    file_bind,
    pool,
    hold_operation,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await sync_async_wrapper(tx.session.execute(INSERT))
            async with sync_async_cm_wrapper(tx.savepoint()):
                await hold_operation(tx)

    await hold_operation.release()
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


async def test_nested_operation_after_the_block(
    uow, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    async def nested() -> None:
        with pytest.raises(NoActiveTransactionError):
            async with sync_async_cm_wrapper(tx._operation()):
                pass  # pragma: no cover

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            session = tx.session
            await hold_operation(tx, nested)

    await hold_operation.release()
    with pytest.raises(InvalidRequestError):
        await sync_async_wrapper(session.execute(text("SELECT 1")))


async def test_close_error_of_the_block(
    sa_bind, uow, monkeypatch, sync_async_cm_wrapper
):
    _patch_close(monkeypatch, sa_bind)
    error = ValueError("block")

    with pytest.raises(ValueError) as raised:
        async with sync_async_cm_wrapper(uow.transaction()):
            raise error
    assert raised.value is error
    assert raised.value.__notes__ == [NOTE]

    with pytest.raises(RuntimeError, match="cleanup"):
        async with sync_async_cm_wrapper(uow.transaction()):
            pass


@pytest.mark.parametrize("operation_fails", [False, True])
async def test_close_error_of_the_operation(
    operation_fails, sa_bind, uow, hold_operation, monkeypatch, sync_async_cm_wrapper
):
    _patch_close(monkeypatch, sa_bind)
    error = ValueError("operation")

    async def during() -> None:
        raise error

    with pytest.raises(ConcurrentSessionError) as block:
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await hold_operation(tx, during if operation_fails else None)
    assert not hasattr(block.value, "__notes__")

    if operation_fails:
        with pytest.raises(ValueError) as raised:
            await hold_operation.release()
        assert raised.value is error
        assert raised.value.__notes__ == [NOTE]
    else:
        with pytest.raises(RuntimeError, match="cleanup"):
            await hold_operation.release()


async def test_failing_begin_ends_the_session(
    sa_bind, uow, monkeypatch, sync_async_cm_wrapper
):
    is_async = isinstance(sa_bind, SQLAlchemyAsyncBind)
    cls = AsyncSession if is_async else Session
    closed = []
    original = cls.close

    if is_async:

        async def begin(self):
            raise RuntimeError("begin")

        async def close(self):
            closed.append(True)
            await original(self)

    else:

        def begin(self):
            raise RuntimeError("begin")

        def close(self):
            closed.append(True)
            original(self)

    monkeypatch.setattr(cls, "begin", begin)
    monkeypatch.setattr(cls, "close", close)

    with pytest.raises(RuntimeError, match="begin"):
        async with sync_async_cm_wrapper(uow.transaction()):
            pass  # pragma: no cover

    assert closed == [True]


async def test_session_is_permanently_closed(
    uow, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        session = tx.session
    with pytest.raises(InvalidRequestError):
        await sync_async_wrapper(session.execute(text("SELECT 1")))

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            session = tx.session
            await hold_operation(tx)
    await hold_operation.release()
    with pytest.raises(InvalidRequestError):
        await sync_async_wrapper(session.execute(text("SELECT 1")))


async def test_gather(file_bind, pool, sync_async_cm_wrapper, sync_async_wrapper):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can interleave on one thread")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    async def query(tx, session) -> None:
        async with tx._operation():
            await session.execute(slow_query)

    with pytest.raises(ConcurrentSessionError):
        async with asyncio.timeout(TIMEOUT):
            async with uow.transaction() as tx:
                first = asyncio.create_task(query(tx, tx.session))
                await asyncio.gather(first, query(tx, tx.session))

    # The block did not wait for it
    assert not first.done()
    async with asyncio.timeout(TIMEOUT):
        await first
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0

    async with uow.transaction() as tx:
        await tx.session.execute(INSERT)
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1


async def test_cancelled_operation_after_the_block(
    file_bind, pool, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can be cancelled")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(ConcurrentSessionError):
        async with uow.transaction() as tx:
            session = tx.session
            await session.execute(INSERT)
            await hold_operation(tx)

    assert pool.checkedout() == 1
    await hold_operation.cancel()
    assert pool.checkedout() == 0
    with pytest.raises(InvalidRequestError):
        await session.execute(text("SELECT 1"))


async def test_suspended_generator(uow, model_class, count_rows, sync_async_cm_wrapper):
    async def suspended(tx):
        async with sync_async_cm_wrapper(tx._operation()):
            yield

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        tx.session.add(model_class(name="a"))
        generator = suspended(tx)
        await generator.__anext__()

    await generator.aclose()
    assert await count_rows() == 1


async def test_overlapping_transactions_have_their_own_guard(
    file_bind, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    second_committed = False

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx1:
            await hold_operation(tx1)
            async with sync_async_cm_wrapper(new_uow(file_bind).transaction()) as tx2:
                async with sync_async_cm_wrapper(tx2._operation()):
                    await sync_async_wrapper(tx2.session.execute(INSERT))
            second_committed = True

    assert second_committed
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1
