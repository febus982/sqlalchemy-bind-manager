"""Statements that run on the session of a transaction, not in a repository."""

import asyncio
import gc
import weakref
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import ForeignKey, event, insert, select, text
from sqlalchemy.ext.asyncio import AsyncAttrs, AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.util import await_only

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager.exceptions import (
    ConcurrentSessionError,
    NoActiveTransactionError,
    ReadOnlyTransactionError,
)
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)

from .conftest import HeldEvent
from .helpers import TIMEOUT, new_uow, session_of


class Base(AsyncAttrs, DeclarativeBase):
    pass


class Book(Base):
    __tablename__ = "book"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(default="")
    tags: Mapped[list["Tag"]] = relationship()


class Tag(Base):
    __tablename__ = "tag"

    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("book.id"))
    # A second query, while the rows of the first one are read
    notes: Mapped[list["Note"]] = relationship(lazy="selectin")


class Note(Base):
    __tablename__ = "note"

    id: Mapped[int] = mapped_column(primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tag.id"))
    # Its rows can only be read with `unique()`
    authors: Mapped[list["Author"]] = relationship(lazy="joined")


class Author(Base):
    __tablename__ = "author"

    id: Mapped[int] = mapped_column(primary_key=True)
    note_id: Mapped[int] = mapped_column(ForeignKey("note.id"))


@pytest.fixture
def is_async(file_bind) -> bool:
    return isinstance(file_bind, SQLAlchemyAsyncBind)


@pytest.fixture
def engine(file_bind, is_async):
    return file_bind.engine.sync_engine if is_async else file_bind.engine


@pytest.fixture
async def uow(file_bind, is_async, sync_async_cm_wrapper):
    """Two books, with two tags each."""
    if is_async:
        async with file_bind.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    else:
        Base.metadata.create_all(file_bind.engine)
    uow = new_uow(file_bind)
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session_of(active_uow).add_all(
            Book(id=i, tags=[Tag(notes=[Note()]), Tag()]) for i in (1, 2)
        )
    return uow


@pytest.fixture
def get_book(sync_async_wrapper):
    async def get(active_uow, book_id: int = 1) -> Book:
        return await sync_async_wrapper(session_of(active_uow).get(Book, book_id))

    return get


@pytest.fixture
def load(is_async):
    async def load(book: Book, name: str = "tags"):
        if is_async:
            return await getattr(book.awaitable_attrs, name)
        return getattr(book, name)

    return load


async def test_lazy_load(uow, get_book, load, sync_async_cm_wrapper):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        book = await get_book(active_uow)
        tags = await load(book)
        assert [len(tag.notes) for tag in tags] == [1, 0]
        async with sync_async_cm_wrapper(active_uow.use_session()):
            assert len(await load(await get_book(active_uow, 2))) == 2


@pytest.mark.parametrize("name", ["tags", "title"])
async def test_refused_while_in_use(
    name, uow, get_book, load, run_elsewhere, sync_async_cm_wrapper
):
    """Relationships, and columns that are not loaded."""
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        book = await get_book(active_uow)
        session_of(active_uow).expire(book, [name])
        async with sync_async_cm_wrapper(active_uow.use_session()):
            with pytest.raises(ConcurrentSessionError):
                await run_elsewhere(load(book, name))
        # The transaction stays usable, one operation at a time
        await run_elsewhere(load(book, name))


async def test_other_operations_are_refused_during_a_load(
    file_bind, uow, get_book, load, run_elsewhere, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        first, second = [await get_book(active_uow, i) for i in (1, 2)]
        held = HeldEvent(file_bind, "before_cursor_execute")
        loading = run_elsewhere(load(first))
        await held.wait_started()
        with pytest.raises(ConcurrentSessionError):
            async with sync_async_cm_wrapper(active_uow.use_session()):
                pass  # pragma: no cover
        with pytest.raises(ConcurrentSessionError):
            await load(second)
        held.release()
        assert len(await loading) == 2
        assert len(await load(second)) == 2


async def test_block_ends_during_a_load(
    file_bind,
    engine,
    uow,
    get_book,
    load,
    run_elsewhere,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    async def start():
        with pytest.raises(ConcurrentSessionError):
            async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
                book = await get_book(active_uow)
                book.title = "lost"
                await sync_async_wrapper(session_of(active_uow).flush())
                held = HeldEvent(file_bind, "before_cursor_execute")
                loading = run_elsewhere(load(book))
                await held.wait_started()
        return held, loading

    held, loading = await start()
    # Only the running load keeps the session alive
    gc.collect()
    assert engine.pool.checkedout() == 1
    held.release()
    async with asyncio.timeout(TIMEOUT):
        tags = await loading
    assert [len(tag.notes) for tag in tags] == [1, 0]
    assert engine.pool.checkedout() == 0
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        assert (await get_book(active_uow)).title == ""


async def test_block_ends_while_reloading_a_column(
    file_bind, engine, uow, get_book, load, run_elsewhere, sync_async_cm_wrapper
):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            book = await get_book(active_uow)
            session_of(active_uow).expire(book, ["title"])
            held = HeldEvent(file_bind, "before_cursor_execute")
            loading = run_elsewhere(load(book, "title"))
            await held.wait_started()
    held.release()
    assert await loading == ""
    assert engine.pool.checkedout() == 0


async def test_cancelled_while_closing_the_session(
    file_bind, engine, is_async, uow, get_book, load, recwarn
):
    """The connection returns to the pool, and is not lost until it is collected."""
    if not is_async:
        pytest.skip("Only asynchronous code can be cancelled")
    with pytest.raises(ConcurrentSessionError):
        async with uow.transaction() as active_uow:
            book = await get_book(active_uow)
            query = HeldEvent(file_bind, "before_cursor_execute")
            loading = asyncio.create_task(load(book))
            await query.wait_started()
    rollback = HeldEvent(file_bind, "rollback")
    query.release()
    await rollback.wait_started()
    loading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loading
    assert engine.pool.checkedout() == 1
    rollback.release()
    async with asyncio.timeout(TIMEOUT):
        while engine.pool.checkedout():
            await asyncio.sleep(0)
    gc.collect()
    assert [str(warning.message) for warning in recwarn] == []


async def test_rows_read_after_the_operation(
    uow, sync_async_cm_wrapper, sync_async_wrapper
):
    """Reading them loads the notes, whose authors are a joined collection."""
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.use_session()) as session:
            stream = await sync_async_wrapper(
                (
                    session.stream
                    if isinstance(session, AsyncSession)
                    else session.execute
                )(select(Tag).order_by(Tag.id))
            )
        tags = await sync_async_wrapper(stream.scalars().all())
    assert [len(tag.notes) for tag in tags] == [1, 0, 1, 0]


async def test_failed_task_is_freed_without_the_garbage_collector(
    uow, sync_async_cm_wrapper
):
    async def fail() -> None:
        # The traceback of the error references `active_uow`, and so its guard
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            assert active_uow
            raise ValueError("block")

    gc.collect()
    gc.disable()
    try:
        task = asyncio.create_task(fail())
        await asyncio.wait([task])
        assert isinstance(task.exception(), ValueError)
        reference = weakref.ref(task)
        del task
        assert reference() is None
    finally:
        gc.enable()


async def test_failed_load_releases_the_guard(
    engine, uow, get_book, load, run_elsewhere, sync_async_cm_wrapper
):
    def fail(*args) -> None:
        raise ValueError("query")

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        book = await get_book(active_uow)
        event.listen(engine, "before_cursor_execute", fail)
        with pytest.raises(ValueError):
            await run_elsewhere(load(book))
        event.remove(engine, "before_cursor_execute", fail)
        assert len(await load(book)) == 2


async def test_cancelled_load_after_the_block(
    file_bind, engine, is_async, uow, get_book, load, sync_async_cm_wrapper
):
    if not is_async:
        pytest.skip("Only asynchronous code can be cancelled")
    with pytest.raises(ConcurrentSessionError):
        async with uow.transaction() as active_uow:
            book = await get_book(active_uow)
            held = HeldEvent(file_bind, "before_cursor_execute")
            loading = asyncio.create_task(load(book))
            await held.wait_started()
    loading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loading
    assert engine.pool.checkedout() == 0


async def test_load_during_the_flush_of_the_commit(
    uow, get_book, is_async, sync_async_cm_wrapper
):
    loaded = []

    def load_tags(session, *args) -> None:
        loaded.extend(len(book.tags) for book in session.dirty)

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session = session_of(active_uow)
        event.listen(
            session.sync_session if is_async else session, "before_flush", load_tags
        )
        (await get_book(active_uow)).title = "stored"

    assert loaded == [2]
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        assert (await get_book(active_uow)).title == "stored"


async def test_other_tasks_are_refused_during_the_commit(
    uow, get_book, load, run_elsewhere, is_async, sync_async_cm_wrapper
):
    if not is_async:
        pytest.skip("The commit of a sync block would hold the event loop")
    attempts: list[asyncio.Future] = []

    def load_elsewhere(*args) -> None:
        # The block has ended, and the session is about to commit
        attempts.append(run_elsewhere(load(book)))
        await_only(asyncio.wait(attempts, timeout=TIMEOUT))

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        book = await get_book(active_uow)
        event.listen(
            session_of(active_uow).sync_session, "before_commit", load_elsewhere
        )

    with pytest.raises(NoActiveTransactionError):
        await attempts[0]


@pytest.mark.parametrize("read_only", [False, True])
async def test_streamed_models_load_their_relationships(
    read_only, uow, is_async, sync_async_cm_wrapper
):
    """Needs a workaround before SQLAlchemy 2.1, see `guard_statements()`."""
    repository_class = SQLAlchemyAsyncRepository if is_async else SQLAlchemyRepository
    async with sync_async_cm_wrapper(uow.transaction(read_only=read_only)) as active:
        stream = repository_class(uow=active, model_class=Tag).stream_find(
            order_by=["id"], batch_size=3
        )
        if isinstance(stream, AsyncIterator):
            batches = [batch async for batch in stream]
        else:
            batches = list(stream)
    assert [[len(tag.notes) for tag in batch] for batch in batches] == [[1, 0, 1], [0]]


async def test_write_in_a_read_only_transaction(
    uow, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction(read_only=True)) as active_uow:
        with pytest.raises(ReadOnlyTransactionError):
            await sync_async_wrapper(session_of(active_uow).execute(insert(Book)))


@pytest.mark.parametrize("statement", [select(Book), text("SELECT 1")])
async def test_statements_on_a_shared_session(
    statement, uow, run_elsewhere, sync_async_cm_wrapper, sync_async_wrapper
):
    async def execute(session) -> None:
        await sync_async_wrapper(session.execute(statement))

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.use_session()) as session:
            with pytest.raises(ConcurrentSessionError):
                await run_elsewhere(execute(session))
            await execute(session)
