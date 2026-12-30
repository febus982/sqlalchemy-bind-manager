"""Relationships of the models returned by the repository methods."""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import joinedload, selectinload

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyBind
from sqlalchemy_bind_manager.exceptions import (
    ModelNotFoundError,
    UnmappedPropertyError,
)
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


BOOK_CURSOR = CursorReference(column="id", value=2)

EVERY_METHOD = pytest.mark.parametrize(
    ("method", "args", "ids"),
    [
        ("get", (1,), [1]),
        ("get_many", ([1, 2],), [1, 2]),
        ("find", (), [1, 2, 3, 4, 5]),
        ("stream_find", (None, ["id"], 2), [1, 2, 3, 4, 5]),
        ("paginated_find", (2,), [1, 2]),
        ("cursor_paginated_find", (2,), [1, 2]),
        ("cursor_paginated_find", (2, BOOK_CURSOR), [3, 4]),
        ("cursor_paginated_find", (1, BOOK_CURSOR, True), [1]),
    ],
)


@pytest.fixture
def statements(store):
    """The statements run on the engine from now on."""
    engine = getattr(store.engine, "sync_engine", store.engine)
    statements: list[str] = []
    event.listen(
        engine,
        "after_cursor_execute",
        lambda connection, cursor, statement, *args: statements.append(statement),
    )
    return statements


@EVERY_METHOD
async def test_load(call, method, args, ids):
    """The relationships can be read once the transaction has ended."""
    result = await call(Book, method, *args, load=["author.publisher", "tags"])
    books = models_of(result)
    assert sorted(book.id for book in books) == ids
    assert [book.author.publisher.id for book in books] == [book.id for book in books]
    assert [len(book.tags) for book in books] == [2] * len(ids)
    if "paginated" in method:
        assert result.page_info.total_items == 5


@EVERY_METHOD
async def test_unknown_name_runs_no_query(call, statements, method, args, ids):
    with pytest.raises(UnmappedPropertyError, match="autor"):
        await call(Book, method, *args, load=["autor"])
    assert statements == []


async def test_stream_refuses_joined_collections(call):
    with pytest.raises(InvalidRequestError):
        await call(Shelf, "stream_find", load=["boxes"])


async def test_get_missing(call):
    with pytest.raises(ModelNotFoundError):
        await call(Book, "get", 100, load=["author"])


@pytest.mark.parametrize(
    ("model_class", "identifier", "key"),
    [
        (Book, 2, {"id": 2}),
        (Book, (2,), {"id": 2}),
        (Book, {"id": 2}, {"id": 2}),
        (Edition, 2, {"number": 2}),
        (Edition, {"number": 2}, {"number": 2}),
        (Seat, (2, 1), {"row": 2, "number": 1}),
        (Seat, {"number": 1, "row": 2}, {"row": 2, "number": 1}),
    ],
)
async def test_get_identifiers(call, model_class, identifier, key):
    name = "author" if model_class is Book else "book"
    for load in (None, [name]):
        model = await call(model_class, "get", identifier, load=load)
        assert {k: getattr(model, k) for k in key} == key
    assert is_loaded(model, name)


@pytest.mark.parametrize(
    ("model_class", "identifier"),
    [
        (Book, (1, 2)),
        (Book, ()),
        (Book, {"nope": 1}),
        (Book, {"id": 1, "nope": 1}),
        (Seat, 1),
        (Seat, {"row": 1}),
    ],
)
async def test_get_malformed_identifier(call, model_class, identifier):
    name = "author" if model_class is Book else "book"
    for load in (None, [name]):
        with pytest.raises(InvalidRequestError, match="primary key"):
            await call(model_class, "get", identifier, load=load)


async def test_get_loads_on_a_model_in_the_session(
    store, transaction, repository_class, sync_async_wrapper
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Book)
        book = await sync_async_wrapper(repo.get(1))
        book.title = "Changed"
        again = await sync_async_wrapper(repo.get(1, load=["tags"]))
        assert again is book
        assert is_loaded(book, "tags")
        assert book.title == "Changed"

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Book)
        assert (await sync_async_wrapper(repo.get(1))).title == "Changed"


async def test_path_through_loaded_objects(
    store, transaction, repository_class, sync_async_wrapper
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Book)
        book = await sync_async_wrapper(repo.get(1, load=["author"]))
        assert not is_loaded(book.author, "publisher")
        await sync_async_wrapper(repo.get(1, load=["author.publisher"]))
        assert is_loaded(book.author, "publisher")


async def test_empty_load(
    transaction, repository_class, sync_async_wrapper, statements
):
    """As without `load`, a model in the session is returned without a query."""
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Book)
        # The session forgets models that nothing refers to
        book = await sync_async_wrapper(repo.get(1))
        statements.clear()
        assert await sync_async_wrapper(repo.get(1, load=[])) is book
        assert statements == []
