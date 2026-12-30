"""Relationships of the models returned by the repository methods."""

from collections.abc import AsyncIterator

import pytest

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyBind
from sqlalchemy_bind_manager.repository import CursorReference

from .relationship_models import Base, Shelf, make_books, make_shelves


@pytest.fixture
async def store(sa_bind, transaction, sync_async_cm_wrapper):
    """A bind whose database has 5 books and 5 shelves."""
    if isinstance(sa_bind, SQLAlchemyBind):
        Base.metadata.create_all(sa_bind.engine)
    else:
        async with sa_bind.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    async with (
        transaction() as active_uow,
        sync_async_cm_wrapper(active_uow.use_session()) as session,
    ):
        session.add_all([*make_books(), *make_shelves()])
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
