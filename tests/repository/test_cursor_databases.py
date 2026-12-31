"""
Cursor pages on every database engine: how each one compares and sorts the values
of the cursors, NULL included.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import DateTime, Index, Numeric, String, Time, select, text
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)

from .cursor_helpers import cursor_at, key, read_pages

# MySQL drops the microseconds by default
Microseconds = DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")
TimeMicroseconds = Time().with_variant(mysql.TIME(fsp=6), "mysql")


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "items"
    __table_args__ = (Index("by_day_time", "day_time", "id"),)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(String(20))
    number: Mapped[int]
    other_id: Mapped[UUID]
    day: Mapped[date]
    day_time: Mapped[datetime] = mapped_column(Microseconds)
    time: Mapped[time] = mapped_column(TimeMicroseconds)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    active: Mapped[bool]


class Line(Base):
    __tablename__ = "lines"
    row: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)


def make_items(names) -> list[Item]:
    """Every column has repeated values, in an order unlike that of the key."""
    start = datetime(2026, 5, 1, 10, 0, 0, 123456)
    return [
        Item(
            id=UUID(int=i * 7 % 11),
            name=name,
            number=-(i % 3),
            other_id=UUID(int=i % 3),
            day=date(2026, 5, 1 + i % 3),
            day_time=start + timedelta(microseconds=i % 3),
            time=time(10, 0, 0, i % 3),
            price=Decimal(i % 3) / 100,
            active=bool(i % 2),
        )
        for i, name in enumerate(names)
    ]


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def make_repo(request, databases):
    """Builds repositories on empty tables of each database engine."""
    config = SQLAlchemyConfig(
        engine_url=databases.url("main", is_async=request.param),
        async_engine=request.param,
    )
    async with SQLAlchemyBindManager(config, metadata=Base.metadata) as manager:
        if request.param:
            bind = manager.get_async_bind()
            async with bind.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            yield lambda model: SQLAlchemyAsyncRepository(bind=bind, model_class=model)
        else:
            bind = manager.get_sync_bind()
            Base.metadata.create_all(bind.engine)
            yield lambda model: SQLAlchemyRepository(bind=bind, model_class=model)


def keys(models) -> list[tuple]:
    return [key(model) for model in models]


async def test_pages_equal_find(make_repo, sync_async_wrapper):
    """With NULL where each database puts it."""
    repo, call = make_repo(Item), sync_async_wrapper
    names = ["b", None, "a", "b", None, "a", "b", "c"]
    await call(repo.save_many(make_items(names)))
    for order_by, full_order in [
        (None, ["id"]),
        ([("number", "desc")], [("number", "desc"), ("id", "desc")]),
        (["name"], ["name", "id"]),
        ([("name", "desc")], [("name", "desc"), ("id", "desc")]),
        (["number", ("name", "desc")], ["number", ("name", "desc"), ("id", "desc")]),
        ([("number", "desc"), "name"], [("number", "desc"), "name", "id"]),
    ]:
        expected = await call(repo.find(order_by=full_order))
        assert len(expected) == 8
        for size in (1, 3):
            models = await read_pages(call, repo, size, order_by=order_by)
            assert keys(models) == keys(expected), (order_by, size)


@pytest.mark.parametrize(
    "column",
    ["number", "other_id", "day", "day_time", "time", "price", "active"],
)
async def test_column_types(make_repo, sync_async_wrapper, column):
    """The values survive the round trip through the cursor."""
    repo, call = make_repo(Item), sync_async_wrapper
    await call(repo.save_many(make_items("abcdefg")))
    expected = await call(repo.find(order_by=[column, "id"]))
    models = await read_pages(call, repo, 2, order_by=[column])
    assert keys(models) == keys(expected)


async def test_text_that_differs_in_case(make_repo, sync_async_wrapper):
    """MySQL finds them equal, and Python doesn't: only the database must compare."""
    repo, call = make_repo(Item), sync_async_wrapper
    await call(repo.save_many(make_items(["a", "A", "b", "B", "a"])))
    expected = await call(repo.find(order_by=["name", "id"]))
    models = await read_pages(call, repo, 1, order_by=["name"])
    assert keys(models) == keys(expected)


async def test_composite_key(make_repo, sync_async_wrapper):
    repo, call = make_repo(Line), sync_async_wrapper
    lines = [(row, number) for row in (1, 2, 3) for number in (1, 2, 3)]
    models = [Line(row=row, number=number) for row, number in lines]
    await call(repo.save_many(models))
    assert keys(await read_pages(call, repo, 2)) == lines


@pytest.mark.parametrize("find_before_cursor", [False, True])
async def test_index_is_used(
    make_repo, databases, sync_async_wrapper, sync_async_cm_wrapper, find_before_cursor
):
    """The other engines choose the plan from the content of the tables."""
    if databases.engine != "sqlite":
        pytest.skip("Only the plans of SQLite are always the same")
    repo = make_repo(Item)
    order_by = [("day_time", "desc")]
    cursor = cursor_at(repo, datetime(2026, 5, 1), UUID(int=1), order_by=order_by)
    stmt = repo._cursor_paginated_query(
        select(Item), cursor, find_before_cursor, order_by=order_by
    )
    async with sync_async_cm_wrapper(repo._use_session()) as session:
        dialect = session.get_bind().dialect
        sql = stmt.compile(dialect=dialect, compile_kwargs={"literal_binds": True})
        result = await sync_async_wrapper(
            session.execute(text(f"EXPLAIN QUERY PLAN {sql}".replace(":", r"\:")))
        )
        plan = [row.detail for row in result]
    searches = [step for step in plan if "by_day_time" in step]
    assert len(searches) == 2, plan
    assert all(step.startswith("SEARCH") for step in searches), plan
