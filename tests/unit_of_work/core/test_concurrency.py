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
import inspect
import threading
from contextlib import suppress

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work import guard as guard_module
from sqlalchemy_bind_manager._unit_of_work.guard import OperationGuard
from sqlalchemy_bind_manager.exceptions import (
    ConcurrentSessionError,
    NoActiveTransactionError,
)

from .conftest import HeldEvent
from .helpers import (
    TIMEOUT,
    count_items,
    create_item_table,
    new_uow,
    slow_query,
)

INSERT = text("INSERT INTO item (id) VALUES (1)")
NOTE = "Ending the session also failed: RuntimeError('cleanup')"


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "item"

    id: Mapped[int] = mapped_column(primary_key=True)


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


@pytest.fixture
def closed(file_bind, monkeypatch) -> list:
    """The sessions closed, once for each call to `close()`."""
    is_async = isinstance(file_bind, SQLAlchemyAsyncBind)
    cls = AsyncSession if is_async else Session
    original = cls.close
    sessions: list = []

    def patched(self):
        sessions.append(self)
        return original(self)

    monkeypatch.setattr(cls, "close", patched)
    return sessions


@pytest.fixture
def savepoint_ends(file_bind) -> list:
    """The savepoints released or rolled back in the database."""
    is_async = isinstance(file_bind, SQLAlchemyAsyncBind)
    engine = file_bind.engine.sync_engine if is_async else file_bind.engine
    ends: list = []
    for name in ("release_savepoint", "rollback_savepoint"):
        event.listen(engine, name, lambda *args: ends.append(args))
    return ends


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
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            await hold_operation(active_uow)
            async with sync_async_cm_wrapper(active_uow.use_session()):
                pass  # pragma: no cover


async def test_operations_are_reentrant(uow, sync_async_cm_wrapper):
    async def child(active_uow):
        async with sync_async_cm_wrapper(active_uow.use_session()):
            pass  # pragma: no cover

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.use_session()):
            async with sync_async_cm_wrapper(active_uow.use_session()):
                pass
            # Leaving the inner operation must not release the outer one
            with pytest.raises(ConcurrentSessionError):
                await asyncio.create_task(child(active_uow))


async def test_sequential_children(uow, sync_async_cm_wrapper):
    async def child(active_uow):
        async with sync_async_cm_wrapper(active_uow.use_session()):
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await asyncio.create_task(child(active_uow))
        await asyncio.create_task(child(active_uow))
        async with sync_async_cm_wrapper(active_uow.use_session()):
            pass


async def test_failed_operation_releases_the_guard(uow, sync_async_cm_wrapper):
    async def child(active_uow):
        async with sync_async_cm_wrapper(active_uow.use_session()):
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        with pytest.raises(ValueError):
            async with sync_async_cm_wrapper(active_uow.use_session()):
                raise ValueError
        await asyncio.create_task(child(active_uow))


async def test_cancelled_operation_releases_the_guard(uow, sync_async_cm_wrapper):
    started = asyncio.Event()

    async def child(active_uow):
        async with sync_async_cm_wrapper(active_uow.use_session()):
            started.set()
            await asyncio.Event().wait()

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        task = asyncio.create_task(child(active_uow))
        async with asyncio.timeout(TIMEOUT):
            await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with sync_async_cm_wrapper(active_uow.use_session()):
            pass


async def test_refused_without_a_transaction(uow, sync_async_cm_wrapper):
    with pytest.raises(NoActiveTransactionError):
        async with sync_async_cm_wrapper(uow.use_session()):
            pass  # pragma: no cover
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        pass
    with pytest.raises(NoActiveTransactionError):
        async with sync_async_cm_wrapper(active_uow.use_session()):
            pass  # pragma: no cover


async def test_close_records_a_running_operation(
    uow, hold_operation, sync_async_cm_wrapper
):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            await hold_operation(active_uow)
    assert active_uow._guard.in_use


async def test_close_records_no_running_operation(uow, sync_async_cm_wrapper):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.use_session()):
            pass
    assert not active_uow._guard.in_use


def test_leave_tells_only_the_last_operation_of_an_ended_block_to_close():
    guard = OperationGuard()
    guard.enter()
    guard.enter()
    assert not guard.leave()
    _close_from_another_thread(guard)
    assert guard.in_use
    assert guard.leave()


def test_leave_does_not_close_when_the_owner_ended_the_block():
    guard = OperationGuard()
    guard.enter()
    guard.close()
    assert not guard.in_use
    assert not guard.leave()


def _close_from_another_thread(guard) -> None:
    other = threading.Thread(target=guard.close)
    other.start()
    other.join(TIMEOUT)


def test_closing_again_keeps_the_first_result():
    guard = OperationGuard()
    guard.enter()
    _close_from_another_thread(guard)
    guard.close()
    assert guard.in_use
    assert guard.leave()

    guard = OperationGuard()
    guard.enter()
    guard.close()
    _close_from_another_thread(guard)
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
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            active_uow.session.add(model_class(name="a"))
            active_uow.after_commit(recorder("hook"))
            await hold_operation(active_uow)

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
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            await sync_async_wrapper(active_uow.session.execute(INSERT))
            await hold_operation(active_uow)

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
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            await sync_async_wrapper(active_uow.session.execute(INSERT))
            await hold_operation(active_uow)
            raise error

    assert raised.value is error
    assert pool.checkedout() == 1
    await hold_operation.release()
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0
    assert invalidated == []


async def test_read_only_exit_while_in_use(uow, hold_operation, sync_async_cm_wrapper):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction(read_only=True)) as active_uow:
            await hold_operation(active_uow)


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
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            session = active_uow.session

            async def insert() -> None:
                await sync_async_wrapper(session.execute(INSERT))

            await hold_operation(active_uow, insert)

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
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            await sync_async_wrapper(active_uow.session.execute(INSERT))
            nested = active_uow.session.begin_nested()
            if inspect.isawaitable(nested):
                await nested
            await sync_async_wrapper(
                active_uow.session.execute(text("INSERT INTO item (id) VALUES (2)"))
            )
            # Still open when the block ends
            await hold_operation(active_uow)

    await hold_operation.release()
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


async def test_nested_operation_after_the_block(
    uow, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    async def nested() -> None:
        with pytest.raises(NoActiveTransactionError):
            async with sync_async_cm_wrapper(active_uow.use_session()):
                pass  # pragma: no cover

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            session = active_uow.session
            await hold_operation(active_uow, nested)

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
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            await hold_operation(active_uow, during if operation_fails else None)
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
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session = active_uow.session
    with pytest.raises(InvalidRequestError):
        await sync_async_wrapper(session.execute(text("SELECT 1")))

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            session = active_uow.session
            await hold_operation(active_uow)
    await hold_operation.release()
    with pytest.raises(InvalidRequestError):
        await sync_async_wrapper(session.execute(text("SELECT 1")))


@pytest.mark.parametrize("insert_first", [True, False])
async def test_gather(
    insert_first, file_bind, pool, sync_async_cm_wrapper, sync_async_wrapper
):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can interleave on one thread")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    async def query(active_uow, session) -> None:
        async with active_uow.use_session():
            await session.execute(slow_query)

    with pytest.raises(ConcurrentSessionError):
        async with asyncio.timeout(TIMEOUT):
            async with uow.transaction() as active_uow:
                if insert_first:
                    await active_uow.session.execute(INSERT)
                first = asyncio.create_task(query(active_uow, active_uow.session))
                await asyncio.gather(first, query(active_uow, active_uow.session))

    # The block did not wait for it
    assert not first.done()
    async with asyncio.timeout(TIMEOUT):
        await first
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0

    async with uow.transaction() as active_uow:
        await active_uow.session.execute(INSERT)
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1


async def test_cancelled_operation_after_the_block(
    file_bind, pool, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can be cancelled")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(ConcurrentSessionError):
        async with uow.transaction() as active_uow:
            session = active_uow.session
            await session.execute(INSERT)
            await hold_operation(active_uow)

    assert pool.checkedout() == 1
    await hold_operation.cancel()
    assert pool.checkedout() == 0
    with pytest.raises(InvalidRequestError):
        await session.execute(text("SELECT 1"))


async def test_suspended_generator(uow, model_class, count_rows, sync_async_cm_wrapper):
    async def suspended(active_uow):
        async with sync_async_cm_wrapper(active_uow.use_session()):
            yield

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        active_uow.session.add(model_class(name="a"))
        generator = suspended(active_uow)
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
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow1:
            await hold_operation(active_uow1)
            async with sync_async_cm_wrapper(
                new_uow(file_bind).transaction()
            ) as active_uow2:
                async with sync_async_cm_wrapper(active_uow2.use_session()):
                    await sync_async_wrapper(active_uow2.session.execute(INSERT))
            second_committed = True

    assert second_committed
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1


async def test_savepoint_entered_while_in_use(
    file_bind, hold_operation, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await hold_operation(active_uow)
        with pytest.raises(ConcurrentSessionError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                pass  # pragma: no cover
        await hold_operation.release()
        await sync_async_wrapper(active_uow.session.execute(INSERT))

    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1


@pytest.mark.parametrize("fails", [False, True])
async def test_savepoint_left_while_in_use(
    fails,
    file_bind,
    pool,
    closed,
    savepoint_ends,
    hold_operation,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = new_uow(file_bind)
    error = ValueError("savepoint") if fails else None
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(type(error) if error else ConcurrentSessionError) as raised:
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            session = active_uow.session
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                await sync_async_wrapper(session.execute(INSERT))
                await hold_operation(active_uow)
                if error:
                    raise error

    if error:
        assert raised.value is error
    assert savepoint_ends == []
    assert closed.count(session) == 0
    assert pool.checkedout() == 1
    await hold_operation.release()
    assert closed.count(session) == 1
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


@pytest.mark.parametrize("release_in_block", [True, False])
@pytest.mark.parametrize("fails", [False, True])
async def test_transaction_is_over_after_a_savepoint_left_in_use(
    fails,
    release_in_block,
    file_bind,
    pool,
    closed,
    calls,
    hold_operation,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = new_uow(file_bind)
    error = ValueError("savepoint") if fails else None
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            session = active_uow.session
            await sync_async_wrapper(session.execute(INSERT))
            active_uow.after_commit(lambda: calls.append("hook"))
            with pytest.raises(type(error) if error else ConcurrentSessionError):
                async with sync_async_cm_wrapper(active_uow.savepoint()):
                    active_uow.after_commit(lambda: calls.append("inner"))
                    await hold_operation(active_uow)
                    if error:
                        raise error

            if release_in_block:
                await hold_operation.release()
            with pytest.raises(NoActiveTransactionError):
                _ = active_uow.session
            with pytest.raises(NoActiveTransactionError):
                active_uow.after_commit(lambda: calls.append("late"))
            for refused in (active_uow.use_session, active_uow.savepoint):
                with pytest.raises(NoActiveTransactionError):
                    async with sync_async_cm_wrapper(refused()):
                        pass  # pragma: no cover

    await hold_operation.release()
    assert calls == []
    assert closed.count(session) == 1
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


@pytest.mark.parametrize("release_in_block", [True, False])
@pytest.mark.parametrize("fails", [False, True])
async def test_enclosing_savepoint_after_a_savepoint_left_in_use(
    fails,
    release_in_block,
    file_bind,
    pool,
    closed,
    savepoint_ends,
    hold_operation,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = new_uow(file_bind)
    error = ValueError("enclosing") if fails else None
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            session = active_uow.session
            with pytest.raises(
                type(error) if error else ConcurrentSessionError
            ) as raised:
                async with sync_async_cm_wrapper(active_uow.savepoint()):
                    await sync_async_wrapper(session.execute(INSERT))
                    with pytest.raises(RuntimeError):
                        async with sync_async_cm_wrapper(active_uow.savepoint()):
                            await hold_operation(active_uow)
                            raise RuntimeError
                    if release_in_block:
                        await hold_operation.release()
                        # Closing the session ends the savepoints
                        savepoint_ends.clear()
                    if error:
                        raise error
            if error:
                assert raised.value is error
            assert savepoint_ends == []

    await hold_operation.release()
    assert closed.count(session) == 1
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


async def test_abandoned_operation_finalised_when_a_savepoint_ends(
    file_bind, pool, closed, monkeypatch, sync_async_cm_wrapper, sync_async_wrapper
):
    if isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("The event loop finalises async generators, not the collector")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    error = ValueError("savepoint")

    class CollectingError(ConcurrentSessionError):
        """Creating it finalises the operation, as a garbage collection can."""

        def __init__(self, *args) -> None:
            super().__init__(*args)
            operation.gen.close()

    async def abandon() -> None:
        operation.__enter__()

    # The rows tell whether the block ended the transaction
    with suppress(ConcurrentSessionError):
        with uow.transaction() as active_uow:
            session = active_uow.session
            operation = active_uow.use_session()
            with pytest.raises(ValueError) as raised:
                with active_uow.savepoint():
                    session.execute(INSERT)
                    await asyncio.create_task(abandon())
                    monkeypatch.setattr(
                        guard_module, "ConcurrentSessionError", CollectingError
                    )
                    raise error
            assert raised.value is error

    # Does nothing if the operation was already finalised
    operation.gen.close()
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0
    assert closed.count(session) == 1
    assert pool.checkedout() == 0


async def test_gather_in_a_savepoint(
    file_bind, pool, sync_async_cm_wrapper, sync_async_wrapper
):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can interleave on one thread")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    async def write(active_uow, session) -> None:
        async with active_uow.use_session():
            await session.execute(INSERT)

    with pytest.raises(ConcurrentSessionError):
        async with asyncio.timeout(TIMEOUT):
            async with uow.transaction() as active_uow:
                async with active_uow.savepoint():
                    first = asyncio.create_task(write(active_uow, active_uow.session))
                    await asyncio.gather(first, write(active_uow, active_uow.session))

    async with asyncio.timeout(TIMEOUT):
        await first
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0

    async with uow.transaction() as active_uow:
        await active_uow.session.execute(INSERT)
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1


async def test_own_exception_in_a_savepoint_while_flushing(
    file_bind, pool, sync_async_cm_wrapper, sync_async_wrapper
):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can interleave on one thread")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    error = ValueError("savepoint")
    # Sent by the flush, while it opens its connection
    held = HeldEvent(file_bind, "savepoint")

    async def flush(active_uow, session) -> None:
        async with active_uow.use_session():
            session.add(Item(id=1))
            await session.flush()

    with pytest.raises(ValueError) as raised:
        async with uow.transaction() as active_uow:
            async with active_uow.savepoint():
                child = asyncio.create_task(flush(active_uow, active_uow.session))
                await held.wait_started()
                raise error

    assert raised.value is error
    held.release()
    async with asyncio.timeout(TIMEOUT):
        await child
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


async def test_child_tasks_in_a_savepoint(
    file_bind, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    async def child(active_uow, item_id: int) -> None:
        async with sync_async_cm_wrapper(active_uow.use_session()):
            active_uow.session.add(Item(id=item_id))
            await sync_async_wrapper(active_uow.session.flush())

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.savepoint()):
            await asyncio.create_task(child(active_uow, 1))
            await asyncio.create_task(child(active_uow, 2))

    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 2


async def test_savepoints_in_an_operation(
    file_bind, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.use_session()):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                await sync_async_wrapper(active_uow.session.execute(INSERT))
            with pytest.raises(ValueError):
                async with sync_async_cm_wrapper(active_uow.savepoint()):
                    active_uow.session.add(Item(id=2))
                    await sync_async_wrapper(active_uow.session.flush())
                    raise ValueError

    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1


# What the database does while a savepoint starts, ends, and ends with an error
SAVEPOINT_EVENTS = ["before_cursor_execute", "release_savepoint", "rollback_savepoint"]


@pytest.mark.parametrize("name", SAVEPOINT_EVENTS)
async def test_block_ends_while_a_savepoint_starts_or_ends(
    name,
    file_bind,
    pool,
    closed,
    run_elsewhere,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    error = ValueError("savepoint")

    async def child(active_uow, session) -> None:
        # Flushed when the savepoint starts
        session.add(Item(id=2))
        async with sync_async_cm_wrapper(active_uow.savepoint()):
            if name != "before_cursor_execute":
                await sync_async_wrapper(session.execute(text("SELECT 1")))
            if name == "rollback_savepoint":
                raise error

    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            session = active_uow.session
            await sync_async_wrapper(session.execute(INSERT))
            held = HeldEvent(file_bind, name)
            running = run_elsewhere(child(active_uow, session))
            await held.wait_started()
            with pytest.raises(ConcurrentSessionError):
                async with sync_async_cm_wrapper(active_uow.use_session()):
                    pass  # pragma: no cover

    assert closed.count(session) == 0
    assert pool.checkedout() == 1
    held.release()
    async with asyncio.timeout(TIMEOUT):
        [result] = await asyncio.gather(running, return_exceptions=True)
    if name == "before_cursor_execute":
        assert isinstance(result, ConcurrentSessionError)
    elif name == "rollback_savepoint":
        assert result is error
    else:
        assert result is None
    assert closed.count(session) == 1
    assert pool.checkedout() == 0
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 0


@pytest.mark.parametrize("name", SAVEPOINT_EVENTS)
async def test_cancelled_while_a_savepoint_starts_or_ends(
    name, file_bind, pool, sync_async_cm_wrapper, sync_async_wrapper
):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can be cancelled")

    uow = new_uow(file_bind)
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    error = ValueError("block")

    async def child(active_uow) -> None:
        active_uow.session.add(Item(id=1))
        async with active_uow.savepoint():
            await active_uow.session.execute(text("SELECT 1"))
            if name == "rollback_savepoint":
                raise RuntimeError

    with pytest.raises(ValueError) as raised:
        async with uow.transaction() as active_uow:
            held = HeldEvent(file_bind, name)
            task = asyncio.create_task(child(active_uow))
            await held.wait_started()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(TIMEOUT):
                    await task
            async with active_uow.use_session():
                pass
            raise error

    assert raised.value is error
    assert pool.checkedout() == 0


@pytest.mark.parametrize("fails", [False, True])
async def test_savepoint_left_after_the_block(
    fails, file_bind, closed, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = new_uow(file_bind)
    error = ValueError("savepoint") if fails else None
    await create_item_table(uow, sync_async_cm_wrapper, sync_async_wrapper)
    entered, leave = asyncio.Event(), asyncio.Event()

    async def child(active_uow) -> None:
        async with sync_async_cm_wrapper(active_uow.savepoint()):
            await sync_async_wrapper(active_uow.session.execute(INSERT))
            entered.set()
            await leave.wait()
            if error:
                raise error

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session = active_uow.session
        task = asyncio.create_task(child(active_uow))
        async with asyncio.timeout(TIMEOUT):
            await entered.wait()

    leave.set()
    with pytest.raises(type(error) if error else NoActiveTransactionError) as raised:
        async with asyncio.timeout(TIMEOUT):
            await task
    if error:
        assert raised.value is error
    assert closed.count(session) == 1
    assert await count_items(uow, sync_async_cm_wrapper, sync_async_wrapper) == 1
