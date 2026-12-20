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
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, PendingRollbackError

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager.exceptions import (
    NoActiveTransactionError,
    ReadOnlyTransactionError,
)

from .helpers import new_uow, session_of, slow_query


@pytest.fixture
def uow(sa_bind, uow_class):
    return uow_class([sa_bind])


@pytest.fixture
def ids(uow, model_class, sync_async_cm_wrapper, sync_async_wrapper):
    """Reads the ids of the table from a new transaction."""

    async def f() -> list[int]:
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            result = await sync_async_wrapper(
                session_of(active_uow).scalars(
                    select(model_class.model_id).order_by("model_id")
                )
            )
            return list(result)

    return f


@pytest.fixture
def write(model_class, sync_async_wrapper):
    """Adds a model with the given id, flushing it unless told otherwise."""

    async def f(active_uow, model_id: int, *, flush: bool = True) -> None:
        model = model_class(model_id=model_id, name=str(model_id))
        session_of(active_uow).add(model)
        if flush:
            await sync_async_wrapper(session_of(active_uow).flush())
            # A later duplicate would conflict with the loaded identity
            session_of(active_uow).expunge(model)

    return f


@pytest.fixture
def begin(write, recorder):
    """
    Starts the outer transaction as most tests need it: a flushed model 1
    and the hook "outer".
    """

    async def f(active_uow) -> None:
        await write(active_uow, 1)
        active_uow.after_commit(recorder("outer"))

    return f


async def test_clean_exit(
    uow, calls, recorder, begin, write, ids, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await begin(active_uow)
        async with sync_async_cm_wrapper(active_uow.savepoint()) as entered:
            assert entered is None
            await write(active_uow, 2)
            active_uow.after_commit(recorder("inner"))
        assert calls == []

    assert await ids() == [1, 2]
    assert calls == ["outer", "inner"]


async def test_outer_rollback_undoes_a_released_savepoint(
    uow, calls, recorder, begin, write, ids, sync_async_cm_wrapper
):
    with pytest.raises(ValueError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            await begin(active_uow)
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                await write(active_uow, 2)
                active_uow.after_commit(recorder("inner"))
            raise ValueError

    assert await ids() == []
    assert calls == []


async def test_failure_keeps_the_outer_transaction(
    uow, calls, recorder, begin, write, ids, sync_async_cm_wrapper
):
    error = RuntimeError("failed")

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await begin(active_uow)
        with pytest.raises(RuntimeError) as raised:
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                await write(active_uow, 2)
                active_uow.after_commit(recorder("inner"))
                raise error
        assert raised.value is error
        await write(active_uow, 3)

    assert await ids() == [1, 3]
    assert calls == ["outer"]


async def test_flush_error_on_exit(
    uow, calls, recorder, begin, write, ids, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await begin(active_uow)
        with pytest.raises(IntegrityError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                active_uow.after_commit(recorder("inner"))
                await write(active_uow, 1, flush=False)
        await write(active_uow, 3)

    assert await ids() == [1, 3]
    assert calls == ["outer"]


async def test_swallowed_flush_error(
    uow,
    calls,
    recorder,
    begin,
    write,
    ids,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await begin(active_uow)
        with pytest.raises(PendingRollbackError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                active_uow.after_commit(recorder("inner"))
                with pytest.raises(IntegrityError):
                    await write(active_uow, 1)
        await write(active_uow, 3)

    assert await ids() == [1, 3]
    assert calls == ["outer"]


async def test_nested_failure_keeps_the_enclosing_savepoint(
    uow, calls, recorder, begin, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await begin(active_uow)
        async with sync_async_cm_wrapper(active_uow.savepoint()):
            active_uow.after_commit(recorder("middle"))
            with pytest.raises(RuntimeError):
                async with sync_async_cm_wrapper(active_uow.savepoint()):
                    active_uow.after_commit(recorder("inner"))
                    raise RuntimeError

    assert calls == ["outer", "middle"]


async def test_failure_discards_released_nested_savepoints(
    uow, calls, recorder, begin, write, ids, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await begin(active_uow)
        with pytest.raises(RuntimeError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                async with sync_async_cm_wrapper(active_uow.savepoint()):
                    await write(active_uow, 2)
                    active_uow.after_commit(recorder("inner"))
                raise RuntimeError

    assert await ids() == [1]
    assert calls == ["outer"]


async def test_hook_registered_after_a_failed_savepoint(
    uow, calls, recorder, begin, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await begin(active_uow)
        with pytest.raises(RuntimeError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                active_uow.after_commit(recorder("inner"))
                raise RuntimeError
        active_uow.after_commit(recorder("after"))

    assert calls == ["outer", "after"]


async def test_cancellation(
    sa_bind, uow, calls, recorder, begin, write, ids, sync_async_cm_wrapper
):
    if not isinstance(sa_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can be cancelled")

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await begin(active_uow)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                async with sync_async_cm_wrapper(active_uow.savepoint()):
                    await write(active_uow, 2)
                    active_uow.after_commit(recorder("inner"))
                    await asyncio.Event().wait()
        await write(active_uow, 3)

    assert await ids() == [1, 3]
    assert calls == ["outer"]


async def test_cancelled_statement_loses_the_outer_transaction(
    file_bind, calls, recorder
):
    if not isinstance(file_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous code can be cancelled")

    uow = new_uow(file_bind)
    async with uow.transaction() as active_uow:
        await session_of(active_uow).execute(
            text("CREATE TABLE item (id INTEGER PRIMARY KEY)")
        )

    with pytest.raises(PendingRollbackError):
        async with uow.transaction() as active_uow:
            await session_of(active_uow).execute(
                text("INSERT INTO item (id) VALUES (1)")
            )
            active_uow.after_commit(recorder("outer"))
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    async with active_uow.savepoint():
                        await session_of(active_uow).execute(slow_query)

    async with uow.transaction() as active_uow:
        count = await session_of(active_uow).scalar(text("SELECT count(*) FROM item"))
    assert count == 0
    assert calls == []


async def test_refused_without_a_transaction(uow, sync_async_cm_wrapper):
    with pytest.raises(NoActiveTransactionError):
        async with sync_async_cm_wrapper(uow.savepoint()):
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        pass

    with pytest.raises(NoActiveTransactionError):
        async with sync_async_cm_wrapper(active_uow.savepoint()):
            pass


async def test_read_only(
    uow, model_class, write, ids, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction(read_only=True)) as active_uow:
        async with sync_async_cm_wrapper(active_uow.savepoint()):
            await sync_async_wrapper(
                session_of(active_uow).execute(select(model_class))
            )

        with pytest.raises(ReadOnlyTransactionError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                await write(active_uow, 2, flush=False)

    assert await ids() == []


async def test_pending_error_on_entry(
    uow, calls, recorder, write, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await write(active_uow, 1)

    with pytest.raises(PendingRollbackError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            active_uow.after_commit(recorder("outer"))
            await write(active_uow, 1, flush=False)
            with pytest.raises(IntegrityError):
                async with sync_async_cm_wrapper(active_uow.savepoint()):
                    pass

    assert calls == []
