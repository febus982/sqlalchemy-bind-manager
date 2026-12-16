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
import contextlib
import gc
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


@pytest.fixture
def uow(sa_bind, uow_class):
    return uow_class([sa_bind])


async def test_second_owner_is_refused(uow, hold_operation, sync_async_cm_wrapper):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await hold_operation(tx)
            with tx._operation():
                pass  # pragma: no cover


async def test_operations_are_reentrant(uow, sync_async_cm_wrapper):
    async def child(tx):
        with tx._operation():
            pass  # pragma: no cover

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        with tx._operation():
            with tx._operation():
                pass
            # Leaving the inner operation must not release the outer one
            with pytest.raises(ConcurrentSessionError):
                await asyncio.create_task(child(tx))


async def test_sequential_children(uow, sync_async_cm_wrapper):
    async def child(tx):
        with tx._operation():
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        await asyncio.create_task(child(tx))
        await asyncio.create_task(child(tx))
        with tx._operation():
            pass


async def test_failed_operation_releases_the_guard(uow, sync_async_cm_wrapper):
    async def child(tx):
        with tx._operation():
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        with pytest.raises(ValueError):
            with tx._operation():
                raise ValueError
        await asyncio.create_task(child(tx))


async def test_cancelled_operation_releases_the_guard(uow, sync_async_cm_wrapper):
    started = asyncio.Event()

    async def child(tx):
        with tx._operation():
            started.set()
            await asyncio.Event().wait()

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        task = asyncio.create_task(child(tx))
        async with asyncio.timeout(TIMEOUT):
            await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with tx._operation():
            pass


async def test_refused_without_a_transaction(uow, sync_async_cm_wrapper):
    with pytest.raises(NoActiveTransactionError):
        uow._operation()
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        pass
    with pytest.raises(NoActiveTransactionError):
        with tx._operation():
            pass  # pragma: no cover


async def test_close_records_a_running_operation(
    uow, hold_operation, sync_async_cm_wrapper
):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await hold_operation(tx)
    assert tx._guard.in_use
    # The fixture ends the operation after the block, which must not raise


async def test_close_records_no_running_operation(uow, sync_async_cm_wrapper):
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        with tx._operation():
            pass
    assert not tx._guard.in_use


def test_leaving_an_operation_while_the_lock_is_held_by_the_same_thread():
    # Allocating the error can finalise an abandoned generator suspended in
    # an operation of this guard, which leaves it while the lock is held.
    guard = OperationGuard()

    def leave_with_the_lock_held() -> None:
        operation = guard.operation()
        operation.__enter__()
        with guard._lock:
            operation.__exit__(None, None, None)

    thread = threading.Thread(target=leave_with_the_lock_held, daemon=True)
    thread.start()
    thread.join(TIMEOUT)
    assert not thread.is_alive()


def _patch_session(monkeypatch, bind, name, after, *, call_original=True):
    """
    Replaces a method of the session class of `bind`: it runs the original
    (unless told otherwise), then calls `after`.
    """
    is_async = isinstance(bind, SQLAlchemyAsyncBind)
    cls = AsyncSession if is_async else Session
    original = getattr(cls, name)

    if is_async:

        async def patched(self, *args, **kwargs):
            if call_original:
                await original(self, *args, **kwargs)
            after()

    else:

        def patched(self, *args, **kwargs):
            if call_original:
                original(self, *args, **kwargs)
            after()

    monkeypatch.setattr(cls, name, patched)


def _fail_cleanup() -> None:
    raise RuntimeError("cleanup")


@pytest.fixture
def invalidated(file_bind) -> list:
    """The connections invalidated in the pool of `file_bind`."""
    engine = file_bind.engine
    pool = (
        engine.sync_engine.pool
        if isinstance(file_bind, SQLAlchemyAsyncBind)
        else engine.pool
    )
    connections: list = []
    event.listen(pool, "invalidate", lambda *args: connections.append(args))
    return connections


NOTE = "Ending the session also failed: RuntimeError('cleanup')"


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
    file_bind, invalidated, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await sync_async_wrapper(
                tx.session.execute(text("INSERT INTO item (id) VALUES (1)"))
            )
            await hold_operation(tx)

    assert len(invalidated) == 1
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


async def test_failing_block_keeps_its_exception(
    file_bind, invalidated, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    error = ValueError("block")

    with pytest.raises(ValueError) as raised:
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await sync_async_wrapper(
                tx.session.execute(text("INSERT INTO item (id) VALUES (1)"))
            )
            await hold_operation(tx)
            raise error

    assert raised.value is error
    assert len(invalidated) == 1
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


async def test_read_only_exit_while_in_use(uow, hold_operation, sync_async_cm_wrapper):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction(read_only=True)) as tx:
            await hold_operation(tx)


@pytest.mark.parametrize("failing", [False, True])
async def test_cleanup_error_is_a_note(
    failing, sa_bind, uow, hold_operation, monkeypatch, sync_async_cm_wrapper
):
    _patch_session(monkeypatch, sa_bind, "invalidate", _fail_cleanup)
    error = ValueError("block")

    with pytest.raises(ValueError if failing else ConcurrentSessionError) as raised:
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await hold_operation(tx)
            if failing:
                raise error

    assert raised.value.__notes__ == [NOTE]
    if failing:
        assert raised.value is error


@pytest.mark.parametrize("failing", [False, True])
async def test_close_error_is_a_note(
    failing, sa_bind, uow, monkeypatch, sync_async_cm_wrapper
):
    _patch_session(monkeypatch, sa_bind, "close", _fail_cleanup)
    error = ValueError("block")

    with pytest.raises(ValueError if failing else RuntimeError) as raised:
        async with sync_async_cm_wrapper(uow.transaction()):
            if failing:
                raise error

    if failing:
        assert raised.value is error
        assert raised.value.__notes__ == [NOTE]
    else:
        assert str(raised.value) == "cleanup"


async def test_failing_begin_ends_the_session(
    sa_bind, uow, monkeypatch, sync_async_cm_wrapper
):
    closed = []
    _patch_session(monkeypatch, sa_bind, "begin", _fail_cleanup, call_original=False)
    _patch_session(monkeypatch, sa_bind, "close", lambda: closed.append(True))

    with pytest.raises(RuntimeError, match="cleanup"):
        async with sync_async_cm_wrapper(uow.transaction()):
            pass  # pragma: no cover

    assert closed == [True]


async def test_session_is_permanently_closed(
    uow, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        session = tx.session

    with pytest.raises(InvalidRequestError):
        await sync_async_wrapper(session.execute(text("SELECT 1")))


async def test_gather(file_bind, sync_async_cm_wrapper, sync_async_wrapper):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can interleave on one thread")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    async def query(tx) -> None:
        # The session is invalidated under it: an error is expected
        with tx._operation(), contextlib.suppress(Exception):
            await tx.session.execute(slow_query)

    with pytest.raises(ConcurrentSessionError):
        async with uow.transaction() as tx:
            await tx.session.execute(text("INSERT INTO item (id) VALUES (1)"))
            first = asyncio.create_task(query(tx))
            await asyncio.gather(first, query(tx))

    async with asyncio.timeout(TIMEOUT):
        await first
    # An error of the first task keeps its cursor, and the write lock of
    # SQLite, until it is collected
    gc.collect()
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0

    async with uow.transaction() as tx:
        await tx.session.execute(text("INSERT INTO item (id) VALUES (1)"))
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1


async def test_operation_ending_after_the_block(
    uow, hold_operation, sync_async_cm_wrapper
):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await hold_operation(tx)

    # Raises the error of the operation, if it ended with one
    await hold_operation.release()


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
                with tx2._operation():
                    await sync_async_wrapper(
                        tx2.session.execute(text("INSERT INTO item (id) VALUES (1)"))
                    )
            second_committed = True

    assert second_committed
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1


async def test_suspended_generator(uow, model_class, count_rows, sync_async_cm_wrapper):
    def suspended(tx):
        with tx._operation():
            yield

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        tx.session.add(model_class(name="a"))
        generator = suspended(tx)
        next(generator)

    generator.close()
    assert await count_rows() == 1
