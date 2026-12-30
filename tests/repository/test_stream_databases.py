"""
Streams on every database engine. The drivers differ in what they do with an
open result when the connection runs another statement: the ones for MySQL
drop its unread rows, with no error.
"""

import inspect
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import ForeignKey
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager._repository import base_repository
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
    boxes: Mapped[list["Box"]] = relationship(lazy="selectin")


class Box(Base):
    __tablename__ = "boxes"
    id: Mapped[int] = mapped_column(primary_key=True)
    shelf_id: Mapped[int] = mapped_column(ForeignKey("shelves.id"))


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def server_bind(request, databases):
    config = SQLAlchemyConfig(
        engine_url=databases.url("main", is_async=request.param),
        async_engine=request.param,
    )
    async with SQLAlchemyBindManager(config, metadata=Base.metadata) as manager:
        if request.param:
            bind = manager.get_async_bind()
            async with bind.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        else:
            bind = manager.get_sync_bind()
            Base.metadata.create_all(bind.engine)
        yield bind


@pytest.fixture
def server_transaction(server_bind, sync_async_cm_wrapper):
    is_async = inspect.iscoroutinefunction(server_bind.engine.dispose)
    uow = (AsyncUnitOfWork if is_async else UnitOfWork)([server_bind])
    return lambda: sync_async_cm_wrapper(uow.transaction())


def repository_of(uow, model_class):
    is_async = isinstance(uow, AsyncUnitOfWork)
    repository = SQLAlchemyAsyncRepository if is_async else SQLAlchemyRepository
    return repository(uow=uow, model_class=model_class)


async def iterate(stream):
    if isinstance(stream, AsyncIterator):
        async for batch in stream:
            yield batch
    else:
        for batch in stream:
            yield batch


async def check_operations_between_lists(transaction, call) -> None:
    async with transaction() as active_uow:
        books = repository_of(active_uow, Book)
        await call(books.save_many([Book(id=n) for n in range(1, 8)]))

    ids = []
    async with transaction() as active_uow:
        books = repository_of(active_uow, Book)
        shelves = repository_of(active_uow, Shelf)
        async for batch in iterate(books.stream_find(order_by=["id"], batch_size=2)):
            ids.append([book.id for book in batch])
            assert len(await call(books.find({"id": 7}))) == 1
            await call(shelves.save(Shelf(boxes=[Box(), Box()])))
    assert ids == [[1, 2], [3, 4], [5, 6], [7]]

    # `selectin` loading runs a query of its own for each batch
    async with transaction() as active_uow:
        shelves = repository_of(active_uow, Shelf)
        stream = shelves.stream_find(order_by=["id"], batch_size=3)
        boxes = [[len(s.boxes) for s in batch] async for batch in iterate(stream)]
    assert boxes == [[2, 2, 2], [2]]


async def test_operations_between_lists(server_transaction, sync_async_wrapper):
    await check_operations_between_lists(server_transaction, sync_async_wrapper)


@pytest.mark.parametrize("databases", ["sqlite"], indirect=True)
async def test_result_read_by_the_driver_at_once(
    server_transaction, sync_async_wrapper, monkeypatch
):
    """The code used on MySQL, run without a server."""
    monkeypatch.setattr(base_repository, "UNBUFFERED_DIALECTS", {"sqlite"})
    await check_operations_between_lists(server_transaction, sync_async_wrapper)
