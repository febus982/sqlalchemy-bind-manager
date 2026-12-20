"""
The streaming pattern of the design document, on a SQLite file so that the
pool has several connections: a method yielding results inside
`_transaction()`, outside `_session()`.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, closing

import pytest
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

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
        with self._transaction(read_only=True) as repo:
            with repo._session() as session:
                result = session.scalars(
                    repo._find_query(order_by=["id"]).execution_options(
                        yield_per=batch_size
                    )
                )
            while True:
                with repo._session():
                    books = result.fetchmany(batch_size)
                if not books:
                    return
                yield from books


class AsyncBookRepository(SQLAlchemyAsyncRepository[Book]):
    _model = Book

    async def stream_all(self, batch_size: int = 2) -> AsyncIterator[Book]:
        async with self._transaction(read_only=True) as repo:
            async with repo._session() as session:
                result = await session.stream_scalars(repo._find_query(order_by=["id"]))
            while True:
                async with repo._session():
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
