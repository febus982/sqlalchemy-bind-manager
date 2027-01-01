"""Relationships of the models returned by the repository methods."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import joinedload, selectinload

from sqlalchemy_bind_manager.exceptions import (
    ModelNotFoundError,
    UnmappedPropertyError,
)

from .cursor_helpers import cursor_at
from .relationship_models import (
    Book,
    Customer,
    Edition,
    Seat,
    Shelf,
    collect,
    is_loaded,
    make_customers,
)

# Stands for the cursor of the model 2, which only its repository can build
AT_2 = object()


@pytest.fixture(params=["uow", "bind"])
def call(request, store, repository_class, transaction, sync_async_wrapper):
    """
    Calls a method of a repository, built with a unit of work or with a bind,
    and returns its result once the transaction has ended.
    """

    async def run(repo, method, *args, **kwargs):
        if kwargs.get("cursor") is AT_2:
            kwargs["cursor"] = cursor_at(repo, 2)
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


def counted(method: str) -> dict[str, bool]:
    """The arguments that make a page have `total_items`."""
    return {"count_total": True} if method == "cursor_paginated_find" else {}


@pytest.mark.parametrize(
    ("method", "kwargs", "ids"),
    [
        ("get", {"identifier": 1}, [1]),
        ("get_many", {"identifiers": [1, 2]}, [1, 2]),
        ("find", {}, [1, 2, 3, 4, 5]),
        ("paginated_find", {"items_per_page": 2}, [1, 2]),
        ("cursor_paginated_find", {"items_per_page": 2}, [1, 2]),
        ("cursor_paginated_find", {"items_per_page": 2, "cursor": AT_2}, [3, 4]),
        (
            "cursor_paginated_find",
            {"items_per_page": 1, "cursor": AT_2, "find_before_cursor": True},
            [1],
        ),
    ],
)
async def test_joined_collections_can_be_read(call, method, kwargs, ids):
    result = await call(Shelf, method, **kwargs, **counted(method))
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

    async def f(model_class, values, find_before_cursor, option):
        async with transaction() as active_uow:
            repo = repository_class(uow=active_uow, model_class=model_class)
            stmt = repo._cursor_paginated_query(
                select(model_class),
                cursor=cursor_at(repo, *values),
                find_before_cursor=find_before_cursor,
                items_per_page=2,
            ).options(option)
            async with sync_async_cm_wrapper(active_uow.use_session()) as session:
                result = await sync_async_wrapper(session.execute(stmt))
                return result.scalars().unique().all()

    return f


@pytest.mark.parametrize(
    ("find_before_cursor", "ids"), [(False, [2, 3, 4, 5]), (True, [1, 2])]
)
async def test_cursor_query_accepts_options(cursor_page, find_before_cursor, ids):
    """The page has the model at the cursor, and one more than it needs."""
    option = selectinload(Book.tags)
    books = await cursor_page(Book, (2,), find_before_cursor, option)
    assert [book.id for book in books] == ids
    assert all(is_loaded(book, "tags") for book in books)


async def test_cursor_query_with_a_renamed_key(cursor_page):
    editions = await cursor_page(Edition, (2,), False, joinedload(Edition.book))
    assert [edition.number for edition in editions] == [2, 3, 4, 5]
    assert all(is_loaded(edition, "book") for edition in editions)


async def test_cursor_query_with_a_composite_key(cursor_page):
    seats = await cursor_page(Seat, (2, 2), False, joinedload(Seat.book))
    keys = [(seat.row, seat.number) for seat in seats]
    assert keys == [(2, 2), (3, 1), (3, 2), (4, 1)]


EVERY_METHOD = pytest.mark.parametrize(
    ("method", "kwargs", "ids"),
    [
        ("get", {"identifier": 1}, [1]),
        ("get_many", {"identifiers": [1, 2]}, [1, 2]),
        ("find", {}, [1, 2, 3, 4, 5]),
        ("stream_find", {"order_by": ["id"], "batch_size": 2}, [1, 2, 3, 4, 5]),
        ("paginated_find", {"items_per_page": 2}, [1, 2]),
        ("cursor_paginated_find", {"items_per_page": 2}, [1, 2]),
        ("cursor_paginated_find", {"items_per_page": 2, "cursor": AT_2}, [3, 4]),
        (
            "cursor_paginated_find",
            {"items_per_page": 1, "cursor": AT_2, "find_before_cursor": True},
            [1],
        ),
    ],
)


@EVERY_METHOD
async def test_load(call, method, kwargs, ids):
    """The relationships can be read once the transaction has ended."""
    load = ["author.publisher", "tags"]
    result = await call(Book, method, **kwargs, load=load, **counted(method))
    books = models_of(result)
    assert sorted(book.id for book in books) == ids
    assert [book.author.publisher.id for book in books] == [book.id for book in books]
    assert [len(book.tags) for book in books] == [2] * len(ids)
    if "paginated" in method:
        assert result.page_info.total_items == 5


@EVERY_METHOD
async def test_unknown_name_runs_no_query(call, statements, method, kwargs, ids):
    with pytest.raises(UnmappedPropertyError, match="autor"):
        await call(Book, method, **kwargs, load=["autor"])
    assert statements == []


@pytest.mark.parametrize("name", ["hinted_order", "hinted_orders"])
async def test_joined_hint_in_a_page(
    call, store, repository_class, sync_async_wrapper, statements, name
):
    repo = repository_class(bind=store, model_class=Customer)
    await sync_async_wrapper(repo.save_many(make_customers()))
    statements.clear()

    page = await call(
        Customer, "paginated_find", items_per_page=2, order_by=["id"], load=[name]
    )
    assert len(statements) == 2, statements  # the page and the count
    assert [customer.id for customer in page.items] == [1, 2]
    assert page.page_info.total_items == 4
    if name == "hinted_order":
        assert [customer.hinted_order.id for customer in page.items] == [10, 21]
    else:
        assert [len(customer.hinted_orders) for customer in page.items] == [3, 2]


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


SEATS = [(1, 2), (3, 1)]


@pytest.mark.parametrize(
    "identifiers",
    [
        SEATS,
        [*SEATS, (9, 9)],  # missing ones are skipped
        [{"number": 2, "row": 1}, (3, 1)],
        pytest.param(lambda: iter(SEATS), id="generator"),
    ],
)
@pytest.mark.parametrize("load", [None, ["book"]])
async def test_get_many_composite_keys(call, identifiers, load):
    if callable(identifiers):
        identifiers = identifiers()
    seats = await call(Seat, "get_many", identifiers, load=load)
    assert sorted((seat.row, seat.number) for seat in seats) == SEATS
    assert all(is_loaded(seat, "book") == bool(load) for seat in seats)


async def test_get_many_identifiers_of_one_column(call):
    books = await call(Book, "get_many", [1, (2,), {"id": 3}])
    assert sorted(book.id for book in books) == [1, 2, 3]


@pytest.mark.parametrize("model_class", [Book, Seat])
async def test_get_many_without_identifiers(call, model_class):
    assert await call(model_class, "get_many", []) == []


async def test_get_many_long_list(call):
    """SQLite refuses an OR of 1,000 conditions."""
    keys = [(row, number) for row in range(1, 1001) for number in (1, 2)]
    assert len(await call(Seat, "get_many", keys)) == 10


@pytest.mark.parametrize(
    ("model_class", "identifiers"),
    [
        (Book, [1, (1, 2)]),
        (Book, "12"),
        (Seat, [(1, 1), 1]),
        (Seat, [(1, 1), {"row": 1}]),
        (Seat, (1, 2)),
        (Seat, {"row": 1, "number": 2}),
    ],
)
async def test_get_many_malformed_identifiers(
    call, statements, model_class, identifiers
):
    with pytest.raises(InvalidRequestError):
        await call(model_class, "get_many", identifiers)
    assert statements == []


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


@pytest.mark.parametrize("kwargs", [{}, {"load": []}, {"load": ["author"]}])
async def test_get_always_runs_a_query(
    transaction, repository_class, sync_async_wrapper, statements, kwargs
):
    """As the other methods, also if the model is loaded: changes are flushed first."""
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Book)
        book = await sync_async_wrapper(repo.get(1))
        book.title = "Changed"
        statements.clear()
        assert await sync_async_wrapper(repo.get(1, **kwargs)) is book
        assert book.title == "Changed"
        assert [s.split()[0] for s in statements] == ["UPDATE", "SELECT"]


@pytest.mark.parametrize("kwargs", [{}, {"load": ["boxes"]}])
async def test_get_does_not_find_a_model_deleted_in_the_session(
    store,
    transaction,
    repository_class,
    sync_async_wrapper,
    sync_async_cm_wrapper,
    kwargs,
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Shelf)
        shelf = await sync_async_wrapper(repo.get(1))
        async with sync_async_cm_wrapper(active_uow.use_session()) as session:
            for model in (*shelf.boxes, shelf):
                await sync_async_wrapper(session.delete(model))
        with pytest.raises(ModelNotFoundError):
            await sync_async_wrapper(repo.get(1, **kwargs))
