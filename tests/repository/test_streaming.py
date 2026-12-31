"""
Streams of repositories built with a bind, on a SQLite file so that the pool has
several connections: each stream runs in a transaction of its own. The file
uses WAL, so that a write can commit while a stream holds its cursor.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, closing

import pytest
from sqlalchemy import ForeignKey, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    selectinload,
)

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, UnitOfWork


class Base(DeclarativeBase):
    pass


class Book(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)


class Shelf(Base):
    __tablename__ = "shelves"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(default="")
    boxes: Mapped[list["Box"]] = relationship(lazy="joined")


class Box(Base):
    __tablename__ = "boxes"
    id: Mapped[int] = mapped_column(primary_key=True)
    shelf_id: Mapped[int] = mapped_column(ForeignKey("shelves.id"))


class BookRepository(SQLAlchemyRepository[Book]):
    _model = Book


class AsyncBookRepository(SQLAlchemyAsyncRepository[Book]):
    _model = Book


# Joined collections can't be streamed: the query replaces the mapping's loading
SHELVES = select(Shelf).options(selectinload(Shelf.boxes)).order_by(Shelf.id)


class ShelfRepository(SQLAlchemyRepository[Shelf]):
    _model = Shelf

    def stream_with_boxes(self) -> Iterator[list[Shelf]]:
        yield from self._stream(SHELVES, batch_size=2)


class AsyncShelfRepository(SQLAlchemyAsyncRepository[Shelf]):
    _model = Shelf

    async def stream_with_boxes(self) -> AsyncIterator[list[Shelf]]:
        async for shelves in self._stream(SHELVES, batch_size=2):
            yield shelves


@pytest.fixture
async def sync_bind(tmp_path):
    config = SQLAlchemyConfig(engine_url=f"sqlite:///{tmp_path}/sync.db")
    async with SQLAlchemyBindManager(config, metadata=Base.metadata) as manager:
        bind = manager.get_sync_bind()
        Base.metadata.create_all(bind.engine)
        with bind.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        BookRepository(bind=bind).save_many([Book() for _ in range(5)])
        yield bind


@pytest.fixture
async def async_bind(tmp_path):
    config = SQLAlchemyConfig(
        engine_url=f"sqlite+aiosqlite:///{tmp_path}/async.db", async_engine=True
    )
    async with SQLAlchemyBindManager(config, metadata=Base.metadata) as manager:
        bind = manager.get_async_bind()
        async with bind.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        await AsyncBookRepository(bind=bind).save_many([Book() for _ in range(5)])
        yield bind


def test_sync_bind_streams_with_operations_between_results(sync_bind):
    repo = BookRepository(bind=sync_bind)
    ids = []
    for books in repo.stream_find(order_by=["id"], batch_size=2):
        for book in books:
            assert repo.get(book.id).id == book.id
            ids.append(book.id)
    assert ids == [1, 2, 3, 4, 5]
    assert sync_bind.engine.pool.checkedout() == 0


def test_sync_bind_saves_between_results_commit(sync_bind):
    repo = BookRepository(bind=sync_bind)
    for books in repo.stream_find(order_by=["id"], batch_size=2):
        for book in books:
            repo.save(Book(id=100 + book.id))
    assert [book.id for book in repo.find(search_params={})][-1] == 105
    assert sync_bind.engine.pool.checkedout() == 0


def test_sync_bind_abandoned_stream_does_not_capture_later_calls(sync_bind):
    repo = BookRepository(bind=sync_bind)
    books = repo.stream_find(order_by=["id"], batch_size=2)
    next(books)
    repo.save(Book(id=99))
    assert BookRepository(bind=sync_bind).get(99).id == 99
    books.close()


def test_sync_bind_early_exit_releases_the_connection(sync_bind):
    repo = BookRepository(bind=sync_bind)
    with closing(repo.stream_find(order_by=["id"], batch_size=2)) as books:
        for _ in books:
            break
    assert sync_bind.engine.pool.checkedout() == 0


def test_sync_unit_of_work_streams_in_its_transaction(sync_bind):
    with UnitOfWork([sync_bind]).transaction() as active_uow:
        repo = BookRepository(uow=active_uow)
        stream = repo.stream_find(order_by=["id"], batch_size=2)
        ids = [book.id for books in stream for book in books if repo.get(book.id)]
    assert ids == [1, 2, 3, 4, 5]


def test_sync_bind_custom_stream(sync_bind):
    repo = ShelfRepository(bind=sync_bind)
    repo.save_many([Shelf(boxes=[Box(), Box()]) for _ in range(3)])
    batches = list(repo.stream_with_boxes())
    assert [[len(shelf.boxes) for shelf in batch] for batch in batches] == [[2, 2], [2]]
    assert sync_bind.engine.pool.checkedout() == 0


async def test_async_bind_custom_stream(async_bind):
    repo = AsyncShelfRepository(bind=async_bind)
    await repo.save_many([Shelf(boxes=[Box(), Box()]) for _ in range(3)])
    batches = [batch async for batch in repo.stream_with_boxes()]
    assert [[len(shelf.boxes) for shelf in batch] for batch in batches] == [[2, 2], [2]]
    assert async_bind.engine.pool.checkedout() == 0


async def test_async_bind_streams_with_operations_between_results(async_bind):
    repo = AsyncBookRepository(bind=async_bind)
    ids = []
    async for books in repo.stream_find(order_by=["id"], batch_size=2):
        for book in books:
            assert (await repo.get(book.id)).id == book.id
            ids.append(book.id)
    assert ids == [1, 2, 3, 4, 5]
    assert async_bind.engine.pool.checkedout() == 0


async def test_async_bind_saves_between_results_commit(async_bind):
    repo = AsyncBookRepository(bind=async_bind)
    async for books in repo.stream_find(order_by=["id"], batch_size=2):
        for book in books:
            await repo.save(Book(id=100 + book.id))
    assert [book.id for book in await repo.find()][-1] == 105
    assert async_bind.engine.pool.checkedout() == 0


async def test_async_bind_abandoned_stream_does_not_capture_later_calls(async_bind):
    repo = AsyncBookRepository(bind=async_bind)
    books = repo.stream_find(order_by=["id"], batch_size=2)
    await anext(books)
    await repo.save(Book(id=99))
    assert (await AsyncBookRepository(bind=async_bind).get(99)).id == 99
    await books.aclose()


async def test_async_bind_early_exit_releases_the_connection(async_bind):
    repo = AsyncBookRepository(bind=async_bind)
    async with aclosing(repo.stream_find(order_by=["id"], batch_size=2)) as books:
        async for _ in books:
            break
    assert async_bind.engine.pool.checkedout() == 0


async def test_async_unit_of_work_streams_in_its_transaction(async_bind):
    async with AsyncUnitOfWork([async_bind]).transaction() as active_uow:
        repo = AsyncBookRepository(uow=active_uow)
        stream = repo.stream_find(order_by=["id"], batch_size=2)
        ids = [
            book.id
            async for books in stream
            for book in books
            if await repo.get(book.id)
        ]
    assert ids == [1, 2, 3, 4, 5]


def test_sync_bind_streamed_models_belong_to_the_stream(sync_bind):
    repo = ShelfRepository(bind=sync_bind)
    repo.save(Shelf(name="old"))
    with closing(repo.stream_with_boxes()) as stream:
        for [shelf] in stream:
            shelf.name = "new"
            with pytest.raises(InvalidRequestError, match="already attached"):
                repo.save(shelf)
    # The stream's own transaction stored the change
    assert repo.get(1).name == "new"


async def test_async_bind_streamed_models_belong_to_the_stream(async_bind):
    repo = AsyncShelfRepository(bind=async_bind)
    await repo.save(Shelf(name="old"))
    async with aclosing(repo.stream_with_boxes()) as stream:
        async for [shelf] in stream:
            shelf.name = "new"
            with pytest.raises(InvalidRequestError, match="already attached"):
                await repo.save(shelf)
    # The stream's own transaction stored the change
    assert (await repo.get(1)).name == "new"
