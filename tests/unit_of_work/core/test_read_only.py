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

import pytest
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.orm.attributes import flag_modified

from sqlalchemy_bind_manager.exceptions import ReadOnlyTransactionError
from tests.unit_of_work.core.helpers import session_of


@pytest.fixture
def read_only(sa_bind, uow_class, sync_async_cm_wrapper):
    def open_transaction():
        return sync_async_cm_wrapper(uow_class([sa_bind]).transaction(read_only=True))

    return open_transaction


@pytest.fixture
def seed(sa_bind, uow_class, model_class, sync_async_cm_wrapper, sync_async_wrapper):
    """Commits a model named "a" and returns its id."""

    async def f() -> int:
        async with sync_async_cm_wrapper(
            uow_class([sa_bind]).transaction()
        ) as active_uow:
            model = model_class(name="a")
            session_of(active_uow).add(model)
            await sync_async_wrapper(session_of(active_uow).flush())
            return model.model_id

    return f


@pytest.fixture
def names(sa_bind, uow_class, model_class, sync_async_cm_wrapper, sync_async_wrapper):
    """Reads the table from a new transaction."""

    async def f() -> list[str]:
        async with sync_async_cm_wrapper(
            uow_class([sa_bind]).transaction()
        ) as active_uow:
            result = await sync_async_wrapper(
                session_of(active_uow).scalars(
                    select(model_class.name).order_by(model_class.name)
                )
            )
            return list(result)

    return f


@pytest.mark.parametrize("change", ["add", "change", "delete"])
async def test_flush_raises(
    change, seed, names, read_only, model_class, sync_async_wrapper
):
    await seed()

    with pytest.raises(ReadOnlyTransactionError):
        async with read_only() as active_uow:
            if change == "add":
                session_of(active_uow).add(model_class(name="b"))
            else:
                model = await sync_async_wrapper(
                    session_of(active_uow).scalar(select(model_class))
                )
                if change == "change":
                    model.name = "changed"
                else:
                    await sync_async_wrapper(session_of(active_uow).delete(model))
            await sync_async_wrapper(session_of(active_uow).flush())

    assert await names() == ["a"]


@pytest.mark.parametrize("kind", ["insert", "update", "delete", "insert_table"])
async def test_execute_raises(
    kind, seed, names, read_only, model_class, sync_async_wrapper
):
    await seed()
    statements = {
        "insert": insert(model_class).values(name="b"),
        "update": update(model_class).values(name="changed"),
        "delete": delete(model_class),
        "insert_table": insert(model_class.__table__).values(name="b"),
    }

    with pytest.raises(ReadOnlyTransactionError):
        async with read_only() as active_uow:
            await sync_async_wrapper(session_of(active_uow).execute(statements[kind]))

    assert await names() == ["a"]


@pytest.mark.parametrize("change", ["add", "change", "delete"])
async def test_unflushed_changes_raise_on_exit(
    change, seed, names, read_only, model_class, sync_async_wrapper
):
    await seed()

    with pytest.raises(ReadOnlyTransactionError):
        async with read_only() as active_uow:
            if change == "add":
                session_of(active_uow).add(model_class(name="b"))
            else:
                model = await sync_async_wrapper(
                    session_of(active_uow).scalar(select(model_class))
                )
                if change == "change":
                    model.name = "changed"
                else:
                    await sync_async_wrapper(session_of(active_uow).delete(model))

    assert await names() == ["a"]


async def test_flag_modified_raises_on_exit(
    seed, names, read_only, model_class, sync_async_wrapper
):
    await seed()

    with pytest.raises(ReadOnlyTransactionError):
        async with read_only() as active_uow:
            model = await sync_async_wrapper(
                session_of(active_uow).scalar(select(model_class))
            )
            flag_modified(model, "name")

    assert await names() == ["a"]


async def test_same_value_is_not_a_write(
    seed, read_only, model_class, sync_async_wrapper
):
    await seed()

    async with read_only() as active_uow:
        model = await sync_async_wrapper(
            session_of(active_uow).scalar(select(model_class))
        )
        model.name = "a"


async def test_reads_are_allowed(seed, read_only, model_class, sync_async_wrapper):
    await seed()

    async with read_only() as active_uow:
        count = await sync_async_wrapper(
            session_of(active_uow).scalar(select(func.count()).select_from(model_class))
        )

    assert count == 1


async def test_writable_transaction_is_not_affected(
    sa_bind, uow_class, names, model_class, sync_async_cm_wrapper, sync_async_wrapper
):
    uow = uow_class([sa_bind])
    async with sync_async_cm_wrapper(uow.transaction(read_only=True)) as active_uow:
        await sync_async_wrapper(session_of(active_uow).execute(select(model_class)))

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session_of(active_uow).add(model_class(name="b"))
        await sync_async_wrapper(
            session_of(active_uow).execute(insert(model_class).values(name="c"))
        )

    assert await names() == ["b", "c"]


async def test_block_exception_wins_over_pending_changes(read_only, model_class):
    with pytest.raises(ValueError):
        async with read_only() as active_uow:
            session_of(active_uow).add(model_class(name="b"))
            raise ValueError("boom")
