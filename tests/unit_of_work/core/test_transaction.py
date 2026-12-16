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

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.async_ import AsyncUnitOfWork
from sqlalchemy_bind_manager._unit_of_work.sync import UnitOfWork
from sqlalchemy_bind_manager.exceptions import NoActiveTransactionError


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


async def test_yields_a_new_object_of_the_same_class(
    sa_bind, uow_class, sync_async_cm_wrapper
):
    uow = uow_class([sa_bind])
    session_class = (
        AsyncSession if isinstance(sa_bind, SQLAlchemyAsyncBind) else Session
    )

    async with sync_async_cm_wrapper(uow.transaction()) as tx1:
        assert type(tx1) is type(uow)
        assert tx1 is not uow
        session1 = tx1.session
        assert isinstance(session1, session_class)
    async with sync_async_cm_wrapper(uow.transaction()) as tx2:
        assert tx2.session is not session1


async def test_clean_exit_commits(
    sa_bind,
    uow_class,
    model_class,
    count_rows,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as tx:
        tx.session.add(model_class(name="a"))

    assert await count_rows() == 1


async def test_exception_rolls_back(
    sa_bind,
    uow_class,
    model_class,
    count_rows,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    error = ValueError("boom")
    with pytest.raises(ValueError) as raised:
        async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as tx:
            tx.session.add(model_class(name="a"))
            await sync_async_wrapper(tx.session.flush())
            raise error

    assert raised.value is error
    assert await count_rows() == 0


async def test_read_only_rolls_back(
    sa_bind,
    uow_class,
    count_rows,
    model_class,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    async with sync_async_cm_wrapper(
        uow_class([sa_bind]).transaction(read_only=True)
    ) as tx:
        await sync_async_wrapper(
            tx.session.execute(text("INSERT INTO parent_model (name) VALUES ('a')"))
        )

    assert await count_rows() == 0


@pytest.mark.parametrize("how", ["commit", "read_only", "exception"])
async def test_models_stay_readable(
    sa_bind, uow_class, model_class, how, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = uow_class([sa_bind])
    if how == "read_only":
        # Writes are refused in read-only transactions: load a committed model
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            tx.session.add(model_class(name="a"))
    model = model_class(name="a")
    try:
        async with sync_async_cm_wrapper(
            uow.transaction(read_only=how == "read_only")
        ) as tx:
            if how == "read_only":
                model = await sync_async_wrapper(tx.session.scalar(select(model_class)))
            else:
                tx.session.add(model)
                await sync_async_wrapper(tx.session.flush())
            if how == "exception":
                raise ValueError
    except ValueError:
        pass

    assert model.name == "a"


async def test_tx_is_inactive_after_the_block(
    sa_bind, uow_class, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as tx:
        assert tx.session is not None

    with pytest.raises(NoActiveTransactionError):
        tx.session


async def test_failed_commit_rolls_back(
    sa_bind, uow_class, model_class, count_rows, sync_async_cm_wrapper
):
    uow = uow_class([sa_bind])
    with pytest.raises(IntegrityError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            tx.session.add(model_class(model_id=2, name="other"))
            tx.session.add(model_class(model_id=1, name="a"))
            tx.session.add(model_class(model_id=1, name="duplicate"))

    assert await count_rows() == 0
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        tx.session.add(model_class(model_id=1, name="a"))
    assert await count_rows() == 1


async def test_swallowed_flush_error_fails_the_exit(
    sa_bind,
    uow_class,
    model_class,
    count_rows,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    uow = uow_class([sa_bind])
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        tx.session.add(model_class(model_id=1, name="a"))

    with pytest.raises(PendingRollbackError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            tx.session.add(model_class(model_id=1, name="duplicate"))
            try:
                await sync_async_wrapper(tx.session.flush())
            except IntegrityError:
                pass

    assert await count_rows() == 1


async def test_cancelled_task_rolls_back(
    sa_bind, uow_class, model_class, count_rows, sync_async_cm_wrapper
):
    if not isinstance(sa_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous tasks can be cancelled")

    uow = uow_class([sa_bind])
    inside = asyncio.Event()

    async def task():
        async with uow.transaction() as tx:
            tx.session.add(model_class(name="a"))
            await tx.session.flush()
            inside.set()
            await asyncio.Event().wait()

    running = asyncio.create_task(task())
    async with asyncio.timeout(5):
        await inside.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert await count_rows() == 0
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        tx.session.add(model_class(name="b"))
    assert await count_rows() == 1


async def test_subclass_constructor_is_not_called_again(
    sa_bind, uow_class, sync_async_cm_wrapper
):
    calls = []

    class App(uow_class):
        def __init__(self, binds, clock):
            super().__init__(binds)
            calls.append(self)
            self.clock = clock

    clock = object()
    async with sync_async_cm_wrapper(App([sa_bind], clock).transaction()) as tx:
        assert type(tx) is App
        assert tx.clock is clock

    assert len(calls) == 1


class _Base(DeclarativeBase):
    pass


class _Item(_Base):
    __tablename__ = "item"
    id: Mapped[int] = mapped_column(primary_key=True)


@pytest.mark.parametrize("failure", ["exception", "failed_commit", "cancellation"])
async def test_connection_returns_to_the_pool(
    file_bind, failure, sync_async_cm_wrapper, sync_async_wrapper
):
    is_async = isinstance(file_bind, SQLAlchemyAsyncBind)
    if failure == "cancellation" and not is_async:
        pytest.skip("Only asynchronous tasks can be cancelled")

    uow = (AsyncUnitOfWork if is_async else UnitOfWork)([file_bind])
    pool = file_bind.engine.sync_engine.pool if is_async else file_bind.engine.pool
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        await sync_async_wrapper(
            tx.session.execute(text("CREATE TABLE item (id INTEGER PRIMARY KEY)"))
        )

    inside = asyncio.Event()

    async def block():
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            # The session takes its connection lazily
            await sync_async_wrapper(tx.session.execute(text("SELECT 1")))
            assert pool.checkedout() == 1
            tx.session.add(_Item(id=1))
            if failure == "failed_commit":
                tx.session.add(_Item(id=1))
                return
            await sync_async_wrapper(tx.session.flush())
            if failure == "exception":
                raise ValueError
            inside.set()
            await asyncio.Event().wait()

    if failure == "cancellation":
        running = asyncio.create_task(block())
        async with asyncio.timeout(5):
            await inside.wait()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        with pytest.raises(ValueError if failure == "exception" else IntegrityError):
            await block()

    assert pool.checkedout() == 0
