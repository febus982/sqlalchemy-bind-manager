"""Cursor pages in any order, and the cursors they accept."""

import hashlib
import hmac
from datetime import datetime
from enum import Enum
from typing import ClassVar

import pytest
from sqlalchemy import ForeignKey, String, TypeDecorator, event, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import UserDefinedType

from sqlalchemy_bind_manager._repository.cursors import pagination
from sqlalchemy_bind_manager._repository.cursors.keyset import NullOrder
from sqlalchemy_bind_manager._repository.cursors.pagination import full_order
from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    InvalidCursorError,
    UnmappedPropertyError,
)
from sqlalchemy_bind_manager.repository import (
    CursorPosition,
    LooseCursorCodec,
    StrictCursorCodec,
)

from .cursor_helpers import cursor_at, read_pages
from .relationship_models import Seat


class Code:
    """A value that no codec of the library supports."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Code) and self.text == other.text

    def __hash__(self) -> int:
        return hash(self.text)


class CodeType(TypeDecorator):
    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return value.text

    def process_result_value(self, value, dialect):
        return Code(value)


class LabelsType(TypeDecorator):
    """Its values are lists, which can't be hashed."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return ",".join(value)

    def process_result_value(self, value, dialect):
        return value.split(",")


class RawType(UserDefinedType):
    """A type unknown to SQLAlchemy: 2.0 raises an error, and 2.1 says `object`."""

    cache_ok = True

    @property
    def python_type(self):
        raise NotImplementedError

    def get_col_spec(self, **kwargs):
        return "TEXT"


class Color(Enum):
    RED = "red"


class Base(DeclarativeBase):
    pass


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None]
    rank: Mapped[int]
    level: Mapped[int] = mapped_column(deferred=True)
    day: Mapped[datetime]
    color: Mapped[Color]
    raw: Mapped[str] = mapped_column(RawType, default="same")


class Visit(Base):
    """Its positions look like those of `Event`."""

    __tablename__ = "visits"
    id: Mapped[int] = mapped_column(primary_key=True)
    rank: Mapped[int]


class Ticket(Base):
    __tablename__ = "tickets"
    code: Mapped[Code] = mapped_column(CodeType, primary_key=True)
    labels: Mapped[list[str]] = mapped_column(LabelsType)
    notes: Mapped[list["Note"]] = relationship(lazy="joined")


class Note(Base):
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_code: Mapped[Code] = mapped_column(CodeType, ForeignKey("tickets.code"))


class MemoryCodec:
    """Supports any type, because it keeps the positions."""

    positions: ClassVar[list[CursorPosition]] = []

    @classmethod
    def encode(cls, position):
        cls.positions.append(position)
        return str(len(cls.positions) - 1)

    @classmethod
    def decode(cls, cursor):
        return cls.positions[int(cursor)]


class SignedCursorCodec:
    key = b"secret"

    @classmethod
    def _sign(cls, cursor: str) -> str:
        return hmac.new(cls.key, cursor.encode(), hashlib.sha256).hexdigest()

    @classmethod
    def encode(cls, position):
        cursor = StrictCursorCodec.encode(position)
        return f"{cursor}.{cls._sign(cursor)}"

    @classmethod
    def decode(cls, cursor):
        content, _, signature = cursor.partition(".")
        if not hmac.compare_digest(signature.encode(), cls._sign(content).encode()):
            raise InvalidCursorError("Wrong signature")
        return StrictCursorCodec.decode(content)


@pytest.fixture
async def make_repo(sa_bind, repository_class, sync_async_wrapper):
    """Builds repositories on a database with 7 events, whose values repeat."""
    if hasattr(sa_bind.engine, "sync_engine"):
        async with sa_bind.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    else:
        Base.metadata.create_all(sa_bind.engine)

    def make(model=Event, codec=StrictCursorCodec):
        class Repository(repository_class):
            _model = model
            _cursor_codec = codec

        return Repository(bind=sa_bind)

    names = ["b", None, "a", "b", None, "a", "b"]
    events = [
        Event(
            id=i,
            name=name,
            rank=i % 2,
            level=i % 3,
            day=datetime(2026, 5, 1),
            color=Color.RED,
        )
        for i, name in enumerate(names, start=1)
    ]
    await sync_async_wrapper(make().save_many(events))
    return make


@pytest.fixture
def queries(sa_bind, make_repo):
    """The statements run on the engine from now on."""
    queries: list[str] = []
    event.listen(
        getattr(sa_bind.engine, "sync_engine", sa_bind.engine),
        "after_cursor_execute",
        lambda connection, cursor, statement, *args: queries.append(statement),
    )
    return queries


def ids(models) -> list[int]:
    return [model.id for model in models]


@pytest.mark.parametrize("size", [1, 2, 3, 7, 10])
@pytest.mark.parametrize(
    ("order_by", "full_order"),
    [
        (None, ["id"]),
        (["rank"], ["rank", "id"]),
        ([("rank", "desc")], [("rank", "desc"), ("id", "desc")]),
        (["name"], ["name", "id"]),
        ([("name", "desc")], [("name", "desc"), ("id", "desc")]),
        ([("rank", "desc"), "name"], [("rank", "desc"), "name", "id"]),
        (["name", ("rank", "desc")], ["name", ("rank", "desc"), ("id", "desc")]),
        ([("id", "desc")], [("id", "desc")]),
        (["level"], ["level", "id"]),
        (["raw"], ["raw", "id"]),
    ],
)
async def test_pages_equal_find(
    make_repo, sync_async_wrapper, order_by, full_order, size
):
    repo = make_repo()
    expected = await sync_async_wrapper(repo.find(order_by=full_order))
    models = await read_pages(sync_async_wrapper, repo, size, order_by=order_by)
    assert ids(models) == ids(expected)
    assert len(models) == 7


async def test_pages_with_filters(make_repo, sync_async_wrapper):
    query = {"search_params": {"rank": 1}, "order_by": ["name"]}
    models = await read_pages(sync_async_wrapper, make_repo(), 1, **query)
    assert ids(models) == [5, 3, 1, 7]


async def test_null_order_of_an_unknown_database(
    make_repo, sync_async_wrapper, monkeypatch
):
    """NULL is sorted last by the query itself: SQLite would sort it first."""
    monkeypatch.setattr(
        "sqlalchemy_bind_manager._repository.cursors.pagination.null_order",
        lambda name: NullOrder.UNKNOWN,
    )
    query = {"order_by": ["name"]}
    models = await read_pages(sync_async_wrapper, make_repo(), 2, **query)
    assert ids(models) == [3, 6, 1, 4, 7, 2, 5]


@pytest.mark.parametrize(
    ("model", "order_by", "expected"),
    [
        (Event, None, [("id", "asc")]),
        (Event, ["name"], [("name", "asc"), ("id", "asc")]),
        (Event, [("name", "desc")], [("name", "desc"), ("id", "desc")]),
        (Event, ["id", "name"], [("id", "asc"), ("name", "asc")]),
        (Event, ["id", ("id", "desc")], [("id", "asc")]),
        (Seat, None, [("row", "asc"), ("number", "asc")]),
        (Seat, [("number", "desc")], [("number", "desc"), ("row", "desc")]),
    ],
)
def test_full_order(model, order_by, expected):
    assert full_order(model, order_by) == tuple(expected)


async def test_order_by_generator(make_repo, sync_async_wrapper):
    """It can be read only once."""
    repo, call = make_repo(), sync_async_wrapper
    page = await call(
        repo.cursor_paginated_find(items_per_page=3, order_by=(c for c in ["rank"]))
    )
    assert ids(page.items) == [2, 4, 6]
    end = page.page_info.end_cursor
    page = await call(
        repo.cursor_paginated_find(
            items_per_page=3, cursor=end, order_by=(c for c in ["rank"])
        )
    )
    assert ids(page.items) == [1, 3, 5]


@pytest.mark.parametrize(
    ("order_by", "error"),
    [(["nope"], UnmappedPropertyError), ([("rank", "DESC")], KeyError)],
)
async def test_invalid_order(make_repo, queries, sync_async_wrapper, order_by, error):
    """The same errors as `find()`."""
    repo = make_repo()
    with pytest.raises(error):
        await sync_async_wrapper(repo.find(order_by=order_by))
    with pytest.raises(error):
        await sync_async_wrapper(
            repo.cursor_paginated_find(items_per_page=3, order_by=order_by)
        )
    assert queries == []


@pytest.fixture
def refused(make_repo, queries, sync_async_wrapper):
    """Checks that a cursor is refused before any query runs."""

    async def check(cursor, codec=StrictCursorCodec, **query):
        repo = make_repo(codec=codec)
        with pytest.raises(InvalidCursorError) as error:
            await sync_async_wrapper(
                repo.cursor_paginated_find(items_per_page=3, cursor=cursor, **query)
            )
        assert queries == []
        return str(error.value)

    return check


@pytest.mark.parametrize("codec", [StrictCursorCodec, LooseCursorCodec])
@pytest.mark.parametrize("cursor", ["", "garbage"])
async def test_malformed_cursor(refused, cursor, codec):
    """An empty one, as in `?cursor=`, is not the first page."""
    await refused(cursor, codec)


@pytest.mark.parametrize(
    "query",
    [
        {},
        {"order_by": ["id"]},
        {"order_by": ["level"]},
        {"order_by": [("rank", "desc")]},
        {"order_by": ["rank"], "search_params": {"name": "a"}},
    ],
)
async def test_cursor_of_another_query(make_repo, refused, query):
    cursor = cursor_at(make_repo(), 1, 1, order_by=["rank"])
    message = await refused(cursor, **query)
    assert "search_params" in message
    assert "order_by" in message


async def test_cursor_of_another_model(make_repo, refused):
    await refused(cursor_at(make_repo(Visit), 1))


@pytest.mark.parametrize("codec", [StrictCursorCodec, LooseCursorCodec])
@pytest.mark.parametrize(
    ("order_by", "values"),
    [
        (["rank"], (1,)),
        (["rank"], (1, 1, 1)),
        (["rank"], ()),
        (["rank"], ("1", 1)),
        (["rank"], (True, 1)),
        (["rank"], (None, 1)),
        (["name"], (1, 1)),
        (["day"], (datetime(2026, 5, 1).date(), 1)),
    ],
)
async def test_values_that_dont_match_the_order(
    make_repo, refused, codec, order_by, values
):
    cursor = cursor_at(make_repo(codec=codec), *values, order_by=order_by)
    await refused(cursor, codec, order_by=order_by)


@pytest.mark.parametrize("name", [None, "a"])
async def test_null_is_accepted_in_a_nullable_column(
    make_repo, sync_async_wrapper, name
):
    repo = make_repo()
    cursor = cursor_at(repo, name, 0, order_by=["name"])
    page = await sync_async_wrapper(
        repo.cursor_paginated_find(items_per_page=1, cursor=cursor, order_by=["name"])
    )
    assert ids(page.items) == [2 if name is None else 3]


async def test_loose_codec(make_repo, sync_async_wrapper):
    repo, call = make_repo(codec=LooseCursorCodec), sync_async_wrapper
    page = await call(repo.cursor_paginated_find(items_per_page=3))
    end = page.page_info.end_cursor
    page = await call(
        repo.cursor_paginated_find(
            items_per_page=3, cursor=end, search_params={"rank": 0}
        )
    )
    assert ids(page.items) == [4, 6]
    # Accepted, although it is the position of an `id`
    page = await call(
        repo.cursor_paginated_find(
            items_per_page=3, cursor=end, order_by=[("id", "desc")]
        )
    )
    assert ids(page.items) == [2, 1]


async def test_loose_codec_never_computes_the_hash(
    make_repo, sync_async_wrapper, monkeypatch
):
    """So it can replace the default codec if the hash has a bug."""
    order_by = ["name"]
    page = await sync_async_wrapper(
        make_repo().cursor_paginated_find(items_per_page=3, order_by=order_by)
    )
    strict_cursor = page.page_info.end_cursor

    def broken_hash(*args):
        raise RuntimeError("The hash was computed")

    monkeypatch.setattr(pagination, "query_hash", broken_hash)
    repo, call = make_repo(codec=LooseCursorCodec), sync_async_wrapper
    assert len(await read_pages(call, repo, 2, order_by=order_by)) == 7
    next_page = await call(
        repo.cursor_paginated_find(
            items_per_page=4, cursor=strict_cursor, order_by=order_by
        )
    )
    assert len({*ids(page.items), *ids(next_page.items)}) == 7


async def test_replaced_codec(make_repo, refused, sync_async_wrapper):
    repo = make_repo(codec=SignedCursorCodec)
    models = await read_pages(sync_async_wrapper, repo, 2, order_by=["name"])
    assert len(models) == 7


async def test_replaced_codec_refuses_a_cursor(make_repo, refused):
    cursor = cursor_at(make_repo(), 1)
    assert await refused(cursor, SignedCursorCodec) == "Wrong signature"


async def test_what_can_change_between_pages(make_repo, sync_async_wrapper):
    repo, call = make_repo(), sync_async_wrapper
    end = (
        await call(repo.cursor_paginated_find(items_per_page=3))
    ).page_info.end_cursor
    page = await call(repo.cursor_paginated_find(items_per_page=1, cursor=end, load=[]))
    assert ids(page.items) == [4]
    page = await call(
        repo.cursor_paginated_find(
            items_per_page=5, cursor=end, find_before_cursor=True
        )
    )
    assert ids(page.items) == [1, 2]


async def test_deleted_row(make_repo, sync_async_wrapper):
    """The position remains, also with no row."""
    repo, call = make_repo(), sync_async_wrapper
    end = (
        await call(repo.cursor_paginated_find(items_per_page=3))
    ).page_info.end_cursor
    await call(repo.delete(await call(repo.get(3))))
    page = await call(repo.cursor_paginated_find(items_per_page=2, cursor=end))
    assert ids(page.items) == [4, 5]
    assert page.page_info.has_previous_page
    page = await call(
        repo.cursor_paginated_find(
            items_per_page=2, cursor=end, find_before_cursor=True
        )
    )
    assert ids(page.items) == [1, 2]
    assert page.page_info.has_next_page


@pytest.mark.parametrize("find_before_cursor", [False, True])
async def test_no_items(make_repo, sync_async_wrapper, find_before_cursor):
    repo = make_repo()
    page = await sync_async_wrapper(
        repo.cursor_paginated_find(
            items_per_page=0,
            cursor=cursor_at(repo, 3),
            find_before_cursor=find_before_cursor,
        )
    )
    assert page.items == []
    assert page.page_info.start_cursor is page.page_info.end_cursor is None
    assert page.page_info.has_next_page
    assert page.page_info.has_previous_page


async def test_before_without_a_cursor(make_repo, sync_async_wrapper):
    """There is nothing to be before of: it is the first page."""
    page = await sync_async_wrapper(
        make_repo().cursor_paginated_find(items_per_page=3, find_before_cursor=True)
    )
    assert ids(page.items) == [1, 2, 3]
    assert page.page_info.has_next_page
    assert not page.page_info.has_previous_page


@pytest.mark.parametrize("order_by", [None, ["labels"]])
async def test_custom_type(make_repo, sync_async_wrapper, order_by):
    """SQLAlchemy doesn't know its Python type, so it is not checked."""
    repo, call = make_repo(Ticket, MemoryCodec), sync_async_wrapper
    tickets = [
        Ticket(code=Code(text), labels=["x", text], notes=[Note(), Note()])
        for text in "abc"
    ]
    await call(repo.save_many(tickets))
    models = await read_pages(call, repo, 2, order_by=order_by)
    assert [ticket.code.text for ticket in models] == ["a", "b", "c"]
    assert [len(ticket.notes) for ticket in models] == [2, 2, 2]


async def test_unsupported_type(make_repo, sync_async_wrapper):
    repo, call = make_repo(Ticket), sync_async_wrapper
    await call(repo.save(Ticket(code=Code("a"), labels=[])))
    with pytest.raises(InvalidConfigError, match="Code"):
        await call(repo.cursor_paginated_find(items_per_page=2))


async def test_counting_does_not_sort(make_repo, queries, sync_async_wrapper):
    page = await sync_async_wrapper(
        make_repo().paginated_find(items_per_page=2, order_by=[("name", "desc")])
    )
    assert page.page_info.total_items == 7
    count, models = queries
    assert "count(" in count and "ORDER BY" not in count
    assert "ORDER BY" in models


async def test_the_count_is_optional(make_repo, queries, sync_async_wrapper):
    repo, call = make_repo(), sync_async_wrapper
    page = await call(repo.cursor_paginated_find(items_per_page=3))
    end = page.page_info.end_cursor
    # It can change between pages
    next_page = await call(repo.cursor_paginated_find(items_per_page=3, cursor=end))
    assert [ids(page.items), ids(next_page.items)] == [[1, 2, 3], [4, 5, 6]]
    assert page.page_info.total_items is next_page.page_info.total_items is None
    assert next_page.page_info.has_next_page and next_page.page_info.has_previous_page
    assert len(queries) == 2
    assert not any("count(" in query for query in queries)
    page = await call(
        repo.cursor_paginated_find(items_per_page=3, cursor=end, count_total=True)
    )
    assert page.page_info.total_items == 7


async def test_deferred_column(make_repo, queries, sync_async_wrapper):
    """It is loaded with the page, because the cursor needs it."""
    repo = make_repo()
    await sync_async_wrapper(
        repo.cursor_paginated_find(items_per_page=2, order_by=["level"])
    )
    assert len(queries) == 1


async def test_values_changed_since_the_model_was_read(
    make_repo, sync_async_wrapper, transaction, sync_async_cm_wrapper
):
    """The model keeps the old value, but the database sorts by the new one."""
    call = sync_async_wrapper
    async with transaction() as active_uow:
        repo = type(make_repo())(uow=active_uow)
        kept = await call(repo.find())  # or the session forgets them
        async with sync_async_cm_wrapper(repo._use_session()) as session:
            await call(session.execute(text("UPDATE events SET rank = 10 - id")))
        models = await read_pages(call, repo, 2, order_by=["rank"])
    assert ids(models) == [7, 6, 5, 4, 3, 2, 1]
    assert set(models) == set(kept)


async def test_query_of_a_custom_method(
    make_repo, sync_async_wrapper, sync_async_cm_wrapper
):
    repo = make_repo()
    stmt = repo._cursor_paginated_query(select(Event), cursor=cursor_at(repo, 3))
    async with sync_async_cm_wrapper(repo._use_session()) as session:
        result = await sync_async_wrapper(session.execute(stmt))
        assert ids(result.scalars().unique().all()) == [3, 4, 5, 6, 7]


async def test_helpers_use_the_page_size_of_the_repository(
    make_repo, sync_async_wrapper, sync_async_cm_wrapper
):
    repo, call = make_repo(Visit), sync_async_wrapper
    # More than the default of the library
    repo._max_query_limit = 60
    await call(repo.save_many([Visit(rank=1) for _ in range(61)]))
    async with sync_async_cm_wrapper(repo._use_session()) as session:
        result = await call(
            session.execute(repo._cursor_paginated_query(select(Visit)))
        )
        page = repo._build_cursor_page(result.all(), None)
    assert len(page.items) == page.page_info.items_per_page == 60
    assert page.page_info.has_next_page
