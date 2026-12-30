"""Relationships of the models returned by the repository methods."""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyBind
from sqlalchemy_bind_manager.repository import CursorReference

from .relationship_models import (
    Base,
    Book,
    Edition,
    Seat,
    Shelf,
    is_loaded,
    make_books,
    make_shelves,
)


@pytest.fixture
async def store(sa_bind, transaction, sync_async_cm_wrapper):
    """
    A bind whose database has 5 books and 5 shelves. Each book has an edition
    and two seats.
    """
    if isinstance(sa_bind, SQLAlchemyBind):
        Base.metadata.create_all(sa_bind.engine)
    else:
        async with sa_bind.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    async with (
        transaction() as active_uow,
        sync_async_cm_wrapper(active_uow.use_session()) as session,
    ):
        for book in make_books():
            seats = [Seat(row=book.id, number=n, book=book) for n in (1, 2)]
            session.add_all([book, Edition(number=book.id, book=book), *seats])
        session.add_all(make_shelves())
    return sa_bind


async def collect(result) -> list:
    """The models of a stream, sync or async."""
    if isinstance(result, AsyncIterator):
        return [model async for batch in result for model in batch]
    return [model for batch in result for model in batch]


@pytest.fixture(params=["uow", "bind"])
def call(request, store, repository_class, transaction, sync_async_wrapper):
    """
    Calls a method of a repository, built with a unit of work or with a bind,
    and returns its result once the transaction has ended.
    """

    async def run(repo, method, *args, **kwargs):
        result = getattr(repo, method)(*args, **kwargs)
        if method == "stream_find":
            return await collect(result)
        return await sync_async_wrapper(result)

    async def f(model_class, method, *args, **kwargs):
        if request.param == "bind":
            repo = repository_class(bind=store, model_class=model_class)
            return await run(repo, method, *args, **kwargs)
        async with transaction() as active_uow:
            repo = repository_class(uow=active_uow, model_class=model_class)
            return await run(repo, method, *args, **kwargs)

    return f


def models_of(result) -> list:
    """The models in the result of any method."""
    if isinstance(result, list):
        return result
    return result.items if hasattr(result, "items") else [result]


SHELF_CURSOR = CursorReference(column="id", value=2)


@pytest.mark.parametrize(
    ("method", "args", "ids"),
    [
        ("get", (1,), [1]),
        ("get_many", ([1, 2],), [1, 2]),
        ("find", (), [1, 2, 3, 4, 5]),
        ("paginated_find", (2,), [1, 2]),
        ("cursor_paginated_find", (2,), [1, 2]),
        ("cursor_paginated_find", (2, SHELF_CURSOR), [3, 4]),
        ("cursor_paginated_find", (1, SHELF_CURSOR, True), [1]),
    ],
)
async def test_joined_collections_can_be_read(call, method, args, ids):
    result = await call(Shelf, method, *args)
    shelves = models_of(result)
    assert sorted(shelf.id for shelf in shelves) == ids
    assert [len(shelf.boxes) for shelf in shelves] == [2] * len(ids)
    if "paginated" in method:
        assert result.page_info.total_items == 5


@pytest.fixture
def cursor_page(
    store, transaction, repository_class, sync_async_wrapper, sync_async_cm_wrapper
):
    """
    Runs the query of a cursor page with loader options, as a custom method can.
    """

    async def f(model_class, column, value, is_before_cursor, option):
        async with transaction() as active_uow:
            repo = repository_class(uow=active_uow, model_class=model_class)
            stmt = repo._cursor_paginated_query(
                select(model_class),
                CursorReference(column=column, value=value),
                is_before_cursor=is_before_cursor,
                items_per_page=2,
            ).options(option)
            async with sync_async_cm_wrapper(active_uow.use_session()) as session:
                result = await sync_async_wrapper(session.execute(stmt))
                return result.scalars().unique().all()

    return f


@pytest.mark.parametrize(
    ("is_before_cursor", "ids"), [(False, [2, 3, 4, 5]), (True, [1, 2])]
)
async def test_cursor_query_accepts_options(cursor_page, is_before_cursor, ids):
    """The page has the model at the cursor, and one more than it needs."""
    option = selectinload(Book.tags)
    books = await cursor_page(Book, "id", 2, is_before_cursor, option)
    assert [book.id for book in books] == ids
    assert all(is_loaded(book, "tags") for book in books)


async def test_cursor_query_with_a_renamed_key(cursor_page):
    editions = await cursor_page(Edition, "number", 2, False, joinedload(Edition.book))
    assert [edition.number for edition in editions] == [2, 3, 4, 5]
    assert all(is_loaded(edition, "book") for edition in editions)


async def test_cursor_query_with_a_composite_key(cursor_page):
    seats = await cursor_page(Seat, "row", 2, False, joinedload(Seat.book))
    keys = [(seat.row, seat.number) for seat in seats]
    assert len(set(keys)) == len(keys) == 4
    assert [row for row, _ in keys] == [2, 3, 3, 4]
