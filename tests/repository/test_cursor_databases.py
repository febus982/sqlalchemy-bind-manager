"""
Cursor pages on every database engine: how each one compares and sorts the values
of the cursors, NULL included.
"""

import enum
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import (
    DateTime,
    Enum,
    Index,
    Numeric,
    String,
    Time,
    func,
    select,
    text,
)
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, column_property, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager.exceptions import InvalidConfigError, InvalidCursorError
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, UnitOfWork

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
    hour: Mapped[time] = mapped_column(TimeMicroseconds)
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
            hour=time(10, 0, 0, i % 3),
            price=Decimal(i % 3) / 100,
            active=bool(i % 2),
        )
        for i, name in enumerate(names)
    ]


class Rough(Base):
    """Its values can change when they are stored."""

    __tablename__ = "rough"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime]
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    day: Mapped[date]


class Status(enum.Enum):
    """Its names, values and positions are in different orders."""

    NEW = "m"
    ACTIVE = "z"
    LATE = "a"


class TextStatus(enum.StrEnum):
    NEW = "m"
    ACTIVE = "z"
    LATE = "a"


class Issue(Base):
    __tablename__ = "issues"
    id: Mapped[int] = mapped_column(primary_key=True)
    native: Mapped[Status] = mapped_column(Enum(Status, name="status"))
    nullable_native: Mapped[Status | None] = mapped_column(Enum(Status, name="status"))
    name: Mapped[Status] = mapped_column(Enum(Status, native_enum=False))
    value: Mapped[Status] = mapped_column(
        Enum(Status, native_enum=False, values_callable=lambda e: [x.value for x in e])
    )
    text: Mapped[TextStatus | None] = mapped_column(Enum(TextStatus, native_enum=False))


class MySQLOnly(DeclarativeBase):
    pass


class Labelled(MySQLOnly):
    __tablename__ = "labelled"
    id: Mapped[int] = mapped_column(primary_key=True)
    level: Mapped[str] = mapped_column(Enum("low", "high"))
    labels: Mapped[set[str]] = mapped_column(mysql.SET("a", "b"))
    # Its SQL type can be text, which has no position
    any_level: Mapped[str] = column_property(
        func.coalesce(level, "low", type_=Enum("low", "high"))
    )


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    level: Mapped[str] = mapped_column(Enum("low", "medium", "high", name="level"))
    text_level: Mapped[str] = mapped_column(
        Enum("low", "medium", "high", native_enum=False)
    )
    # A `UUID` on PostgreSQL, and a `str` elsewhere
    token: Mapped[Any] = mapped_column(
        String(36).with_variant(postgresql.UUID(as_uuid=True), "postgresql")
    )
    # MySQL returns a `Decimal`, although the type is an integer
    total: Mapped[int] = column_property(
        select(func.sum(Line.number)).where(Line.row == id).scalar_subquery()
    )

    # SQLAlchemy doesn't know the type of this function
    size: Mapped[int] = column_property(func.length(text_level))


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def bind(request, databases):
    """A bind of each database engine, with empty tables."""
    config = SQLAlchemyConfig(
        engine_url=databases.url("main", is_async=request.param),
        async_engine=request.param,
    )
    async with SQLAlchemyBindManager(config, metadata=Base.metadata) as manager:
        if request.param:
            bind = manager.get_async_bind()
            async with bind.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        else:
            bind = manager.get_sync_bind()
            Base.metadata.create_all(bind.engine)
        yield bind


@pytest.fixture
def make_repo(bind):
    """Builds repositories where each call is a transaction."""
    is_async = isinstance(bind, SQLAlchemyAsyncBind)
    repository = SQLAlchemyAsyncRepository if is_async else SQLAlchemyRepository
    return lambda model: repository(bind=bind, model_class=model)


@pytest.fixture
def transaction(bind, sync_async_cm_wrapper):
    """Opens a transaction shared by several calls."""
    is_async = isinstance(bind, SQLAlchemyAsyncBind)
    uow = (AsyncUnitOfWork if is_async else UnitOfWork)([bind])
    return lambda: sync_async_cm_wrapper(uow.transaction())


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
    ["number", "other_id", "day", "day_time", "hour", "price", "active"],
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


@pytest.mark.parametrize(
    ("column", "values"),
    [
        # MySQL drops the microseconds
        ("at", [datetime(2026, 5, 1, 12, 0, 0, 400_000)] * 4),
        # The scale is 2. SQLite stores every decimal, but not these types
        ("price", [Decimal("1.234"), Decimal("1.234"), Decimal("1.226"), Decimal(1)]),
        ("price", [10, 9, 9, 8]),
        ("day", [datetime(2026, 5, 1, 12)] * 4),
    ],
    ids=["microseconds", "scale", "int", "datetime"],
)
async def test_values_changed_by_the_database(
    databases, make_repo, transaction, sync_async_wrapper, column, values
):
    """The models saved in the same transaction keep the values they were given."""
    if databases.engine == "sqlite" and values[0] == Decimal("1.234"):
        pytest.skip("SQLite stores more decimals than it returns")
    repository, call = type(make_repo(Rough)), sync_async_wrapper
    defaults = {"at": datetime(2026, 5, 1), "price": Decimal(1), "day": date.today()}
    models = [
        Rough(**{**defaults, "id": i, column: value})
        for i, value in enumerate(values, start=1)
    ]
    async with transaction() as active_uow:
        repo = repository(uow=active_uow, model_class=Rough)
        await call(repo.save_many(models))
        expected = await call(repo.find(order_by=[column, "id"]))
        pages = await read_pages(call, repo, 1, order_by=[column])
        assert keys(pages) == keys(expected)


@pytest.fixture
async def tasks(make_repo, sync_async_wrapper):
    levels = ["low", "high", "medium", "low", "high", "medium"]
    lines = [Line(row=i % 3, number=i) for i in range(1, 7)]
    await sync_async_wrapper(make_repo(Line).save_many(lines))
    repo = make_repo(Task)
    is_postgresql = repo._uow._bind.engine.dialect.name == "postgresql"
    tokens = [UUID(int=i % 2) for i in range(6)]
    models = [
        Task(
            id=i,
            level=level,
            text_level=level,
            token=token if is_postgresql else str(token),
        )
        for i, (level, token) in enumerate(zip(levels, tokens), start=1)
    ]
    await sync_async_wrapper(repo.save_many(models))
    return repo


@pytest.mark.parametrize("column", ["text_level", "token", "total", "size"])
async def test_types_that_depend_on_the_database(tasks, sync_async_wrapper, column):
    call = sync_async_wrapper
    expected = await call(tasks.find(order_by=[column, "id"]))
    models = await read_pages(call, tasks, 2, order_by=[column])
    assert keys(models) == keys(expected)
    assert len(models) == 6


async def test_enum_of_strings(tasks, sync_async_wrapper):
    call = sync_async_wrapper
    expected = await call(tasks.find(order_by=["level", "id"]))
    assert len(expected) == 6
    models = await read_pages(call, tasks, 2, order_by=["level"])
    assert keys(models) == keys(expected)


@pytest.fixture
async def issues(make_repo, sync_async_wrapper):
    repo = make_repo(Issue)
    names = ["LATE", "NEW", "ACTIVE", "NEW", "LATE", "ACTIVE", "NEW"]
    models = [
        Issue(
            id=i,
            native=Status[name],
            nullable_native=Status[name] if i % 3 else None,
            name=Status[name],
            value=Status[name],
            text=TextStatus[name] if i % 3 else None,
        )
        for i, name in enumerate(names, start=1)
    ]
    await sync_async_wrapper(repo.save_many(models))
    return repo


@pytest.mark.parametrize("direction", ["asc", "desc"])
@pytest.mark.parametrize(
    "column", ["native", "nullable_native", "name", "value", "text"]
)
async def test_enum_class(issues, sync_async_wrapper, column, direction):
    """The database sorts by the text it stores, which is not always the value."""
    call, order_by = sync_async_wrapper, [(column, direction)]
    expected = await call(issues.find(order_by=[*order_by, ("id", direction)]))
    assert len(expected) == 7
    models = await read_pages(call, issues, 2, order_by=order_by)
    assert keys(models) == keys(expected)
    # Backwards, from the last model
    page = await call(issues.cursor_paginated_find(items_per_page=7, order_by=order_by))
    page = await call(
        issues.cursor_paginated_find(
            items_per_page=3,
            cursor=page.page_info.end_cursor,
            find_before_cursor=True,
            order_by=order_by,
        )
    )
    assert keys(page.items) == keys(expected[3:6])


async def test_enum_sorted_in_another_way_than_the_model(
    issues, databases, sync_async_wrapper, sync_async_cm_wrapper
):
    """Such as after a migration that added a value at the end."""
    if databases.engine != "mysql":
        pytest.skip("Only MySQL changes the values of a column")
    call = sync_async_wrapper
    async with sync_async_cm_wrapper(issues._use_session()) as session:
        ddl = "ALTER TABLE issues MODIFY native ENUM('LATE', 'NEW', 'ACTIVE') NOT NULL"
        await call(session.execute(text(ddl)))
    expected = await call(issues.find(order_by=["native", "id"]))
    assert expected[0].native is Status.LATE
    models = await read_pages(call, issues, 2, order_by=["native"])
    assert keys(models) == keys(expected)


@pytest.mark.parametrize("position", ["NEW", True, -1, 70_000])
async def test_enum_refuses_a_wrong_position(
    issues, databases, sync_async_wrapper, position
):
    if databases.engine != "mysql":
        pytest.skip("Only the cursors of MySQL contain positions")
    cursor = cursor_at(issues, position, 1, order_by=["native"])
    with pytest.raises(InvalidCursorError, match="values"):
        await sync_async_wrapper(
            issues.cursor_paginated_find(
                items_per_page=2, cursor=cursor, order_by=["native"]
            )
        )


@pytest.mark.parametrize("column", ["labels", "any_level"])
async def test_refused_on_mysql(make_repo, databases, sync_async_wrapper, column):
    if databases.engine != "mysql":
        pytest.skip("Only MySQL sorts them in another way than it compares them")
    with pytest.raises(InvalidConfigError, match=column):
        await sync_async_wrapper(
            make_repo(Labelled).cursor_paginated_find(
                items_per_page=2, order_by=[column]
            )
        )


async def test_enum_refuses_an_unknown_text(issues, sync_async_wrapper):
    """Before any query: PostgreSQL would raise an error of the driver."""
    # The column stores the names, so a value is refused too
    for text_ in ("wrong", "m", 1):
        cursor = cursor_at(issues, text_, 1, order_by=["name"])
        with pytest.raises(InvalidCursorError, match="values"):
            await sync_async_wrapper(
                issues.cursor_paginated_find(
                    items_per_page=2, cursor=cursor, order_by=["name"]
                )
            )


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
        select(Item),
        cursor=cursor,
        find_before_cursor=find_before_cursor,
        order_by=order_by,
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
