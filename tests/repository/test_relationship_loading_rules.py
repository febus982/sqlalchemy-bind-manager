"""
What docs/repository/relationships.md says about lazy loading, and about what
does not work. Keep them in sync.
"""

import gc
import warnings
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, closing

import pytest
from sqlalchemy.exc import InvalidRequestError, MissingGreenlet, StatementError
from sqlalchemy.orm.exc import DetachedInstanceError

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager.exceptions import InvalidConfigError

from .relationship_models import (
    Author,
    Book,
    Card,
    Publisher,
    Reader,
    Tag,
    collect,
    is_loaded,
)

# SQLAlchemy 2.0 raises MissingGreenlet, and 2.1 wraps it in a StatementError
IMPLICIT_IO_ERRORS = (MissingGreenlet, StatementError)


def check_implicit_io_refused(read: Callable[[], object]) -> None:
    error = ""
    with warnings.catch_warnings():
        # The driver's coroutine is never awaited. Not `pytest.raises()`, which
        # keeps it alive with the error: its warning would appear in another test
        warnings.simplefilter("ignore", RuntimeWarning)
        try:
            read()
        except IMPLICIT_IO_ERRORS as e:
            error = str(e)
        gc.collect()
    assert "greenlet" in error


@pytest.fixture
def is_async(store) -> bool:
    return isinstance(store, SQLAlchemyAsyncBind)


@pytest.fixture
async def reader(store, repository_class, sync_async_wrapper) -> None:
    """A reader with 2 cards, whose key is 1."""
    repo = repository_class(bind=store, model_class=Reader)
    await sync_async_wrapper(repo.save(Reader(id=1, cards=[Card(), Card()])))


async def check_lazy_loading(books: list[Book], is_async: bool, statements) -> None:
    """Lazy loading works, with one query per model, implicitly only if sync."""
    statements.clear()
    for book in books:
        if is_async:
            check_implicit_io_refused(lambda: book.tags)
            assert len(await book.awaitable_attrs.tags) == 2
        assert len(book.tags) == 2
    assert len(statements) == len(books)


async def check_detached(book: Book, is_async: bool) -> None:
    with pytest.raises(DetachedInstanceError):
        len(book.tags)
    if is_async:
        with pytest.raises(DetachedInstanceError):
            await book.awaitable_attrs.tags


@pytest.mark.parametrize("read_only", [False, True])
async def test_unit_of_work(
    transaction, repository_class, sync_async_wrapper, is_async, statements, read_only
):
    async with transaction(read_only=read_only) as active_uow:
        repo = repository_class(uow=active_uow, model_class=Book)
        books = await sync_async_wrapper(repo.find(order_by=["id"]))
        await check_lazy_loading(books[:3], is_async, statements)

    # What was read in the block stays readable
    assert [len(book.tags) for book in books[:3]] == [2, 2, 2]
    await check_detached(books[4], is_async)


async def test_repository_built_with_a_bind(
    store, repository_class, sync_async_wrapper, is_async
):
    repo = repository_class(bind=store, model_class=Book)
    await check_detached(await sync_async_wrapper(repo.get(1)), is_async)


async def test_stream_with_a_bind(store, repository_class, is_async, statements):
    stream = repository_class(bind=store, model_class=Book).stream_find()
    if isinstance(stream, AsyncIterator):
        async with aclosing(stream):
            books = await anext(stream)
            await check_lazy_loading(books, is_async, statements)
    else:
        with closing(stream):
            await check_lazy_loading(next(stream), is_async, statements)


async def test_relationships_assigned_before_saving(
    store, repository_class, sync_async_wrapper
):
    repo = repository_class(bind=store, model_class=Book)
    author = Author(publisher=Publisher())
    book = await sync_async_wrapper(repo.save(Book(author=author, tags=[Tag()])))
    assert book.author is author
    assert len(book.tags) == 1


async def test_raise_fails_inside_the_block_too(
    reader, transaction, repository_class, sync_async_wrapper
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Reader)
        model = await sync_async_wrapper(repo.get(1))
        with pytest.raises(InvalidRequestError, match="lazy='raise'"):
            len(model.cards)
        await sync_async_wrapper(repo.get(1, load=["cards"]))
        assert len(model.cards) == 2


async def test_collections_too_large_to_load(
    reader,
    transaction,
    repository_class,
    sync_async_wrapper,
    sync_async_cm_wrapper,
    is_async,
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Reader)
        model = await sync_async_wrapper(repo.get(1))
        async with sync_async_cm_wrapper(active_uow.use_session()) as session:
            query = model.write_only_cards.select().limit(1)
            cards = await sync_async_wrapper(session.scalars(query))
            assert len(cards.all()) == 1

        if is_async:
            check_implicit_io_refused(model.dynamic_cards.count)
        else:
            assert model.dynamic_cards.count() == 2

        for name in ("write_only_cards", "dynamic_cards"):
            with pytest.raises(InvalidConfigError, match=name):
                await sync_async_wrapper(repo.get(1, load=[name]))


async def test_subquery_mappings_cannot_be_streamed(reader, store, repository_class):
    repo = repository_class(bind=store, model_class=Reader)
    with pytest.raises(InvalidRequestError):
        await collect(repo.stream_find())


async def test_loaded_relationships_are_not_refreshed(
    store, transaction, repository_class, sync_async_wrapper, sync_async_cm_wrapper
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=Book)
        book = await sync_async_wrapper(repo.get(1, load=["tags"]))
        async with sync_async_cm_wrapper(active_uow.use_session()) as session:
            session.add(Tag(book_id=1))
        await sync_async_wrapper(repo.get(1, load=["tags"]))
        assert len(book.tags) == 2
        assert is_loaded(book, "tags")
