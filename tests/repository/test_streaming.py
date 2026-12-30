"""
The streaming pattern of the design document, on a SQLite file so that the
pool has several connections: a public method yielding results outside
`_get_session()`, which runs in a transaction of its own with a bind. The file
uses WAL, so that a write can commit while a stream holds its cursor.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, closing

import pytest
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import AsyncAdaptedQueuePool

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


class BookRepository(SQLAlchemyRepository[Book]):
    _model = Book

    def stream_all(self, batch_size: int = 2) -> Iterator[Book]:
        with self._get_session() as session:
            result = session.scalars(
                self._find_query(order_by=["id"]).execution_options(
                    yield_per=batch_size
                )
            )
        while True:
            with self._get_session():
                books = result.fetchmany(batch_size)
            if not books:
                return
            yield from books


class AsyncBookRepository(SQLAlchemyAsyncRepository[Book]):
    _model = Book

    async def stream_all(self, batch_size: int = 2) -> AsyncIterator[Book]:
        async with self._get_session() as session:
            result = await session.stream_scalars(self._find_query(order_by=["id"]))
        while True:
            async with self._get_session():
                books = await result.fetchmany(batch_size)
            if not books:
                return
            for book in books:
                yield book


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
        engine_url=f"sqlite+aiosqlite:///{tmp_path}/async.db",
        # The default pool for files only since SQLAlchemy 2.0.38
        engine_options={"poolclass": AsyncAdaptedQueuePool},
        async_engine=True,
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
    for book in repo.stream_all():
        assert repo.get(book.id).id == book.id
        ids.append(book.id)
    assert ids == [1, 2, 3, 4, 5]
    assert sync_bind.engine.pool.checkedout() == 0


def test_sync_bind_saves_between_results_commit(sync_bind):
    repo = BookRepository(bind=sync_bind)
    for book in repo.stream_all():
        repo.save(Book(id=100 + book.id))
    assert [book.id for book in repo.find(search_params={})][-1] == 105
    assert sync_bind.engine.pool.checkedout() == 0


def test_sync_bind_abandoned_stream_does_not_capture_later_calls(sync_bind):
    repo = BookRepository(bind=sync_bind)
    books = repo.stream_all()
    next(books)
    repo.save(Book(id=99))
    assert BookRepository(bind=sync_bind).get(99).id == 99
    books.close()


def test_sync_bind_early_exit_releases_the_connection(sync_bind):
    repo = BookRepository(bind=sync_bind)
    with closing(repo.stream_all()) as books:
        for _ in books:
            break
    assert sync_bind.engine.pool.checkedout() == 0


def test_sync_unit_of_work_streams_in_its_transaction(sync_bind):
    with UnitOfWork([sync_bind]).transaction() as active_uow:
        repo = BookRepository(uow=active_uow)
        ids = [book.id for book in repo.stream_all() if repo.get(book.id)]
    assert ids == [1, 2, 3, 4, 5]


async def test_async_bind_streams_with_operations_between_results(async_bind):
    repo = AsyncBookRepository(bind=async_bind)
    ids = []
    async for book in repo.stream_all():
        assert (await repo.get(book.id)).id == book.id
        ids.append(book.id)
    assert ids == [1, 2, 3, 4, 5]
    assert async_bind.engine.pool.checkedout() == 0


async def test_async_bind_saves_between_results_commit(async_bind):
    repo = AsyncBookRepository(bind=async_bind)
    async for book in repo.stream_all():
        await repo.save(Book(id=100 + book.id))
    assert [book.id for book in await repo.find()][-1] == 105
    assert async_bind.engine.pool.checkedout() == 0


async def test_async_bind_abandoned_stream_does_not_capture_later_calls(async_bind):
    repo = AsyncBookRepository(bind=async_bind)
    books = repo.stream_all()
    await anext(books)
    await repo.save(Book(id=99))
    assert (await AsyncBookRepository(bind=async_bind).get(99)).id == 99
    await books.aclose()


async def test_async_bind_early_exit_releases_the_connection(async_bind):
    repo = AsyncBookRepository(bind=async_bind)
    async with aclosing(repo.stream_all()) as books:
        async for _ in books:
            break
    assert async_bind.engine.pool.checkedout() == 0


async def test_async_unit_of_work_streams_in_its_transaction(async_bind):
    async with AsyncUnitOfWork([async_bind]).transaction() as active_uow:
        repo = AsyncBookRepository(uow=active_uow)
        ids = [book.id async for book in repo.stream_all() if await repo.get(book.id)]
    assert ids == [1, 2, 3, 4, 5]
