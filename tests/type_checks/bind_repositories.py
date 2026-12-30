"""
Typing cases for repositories built with a bind, checked by `mypy --strict`
(see tox.ini). Not collected by pytest: nothing here runs.
"""

from collections.abc import AsyncGenerator, Generator
from typing import assert_type

from sqlalchemy import select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import (
    SQLAlchemyAsyncBind,
    SQLAlchemyBind,
    SQLAlchemyBindManager,
)
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyAsyncRepositoryInterface,
    SQLAlchemyRepository,
    SQLAlchemyRepositoryInterface,
)


class Base(DeclarativeBase):
    pass


class BookModel(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)


class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def stream_custom(self) -> AsyncGenerator[list[BookModel], None]:
        # The type of `select()` changed between SQLAlchemy 2.0 and 2.1
        async for books in self._stream(select(BookModel), batch_size=10):
            yield books


async def check(manager: SQLAlchemyBindManager) -> None:
    sync_bind = manager.get_sync_bind()
    async_bind = manager.get_async_bind()
    assert_type(sync_bind, SQLAlchemyBind)
    assert_type(async_bind, SQLAlchemyAsyncBind)

    books = SQLAlchemyRepository(model_class=BookModel, bind=sync_bind)
    assert_type(books.get(1), BookModel)
    assert_type(books.save_many([BookModel()]), list[BookModel])
    sync_iface: SQLAlchemyRepositoryInterface[BookModel] = books
    assert_type(sync_iface.save_many([BookModel()]), list[BookModel])
    assert_type(books.stream_find(), Generator[list[BookModel], None, None])
    assert_type(sync_iface.stream_find(), Generator[list[BookModel], None, None])

    assert_type(sync_iface.get(1, load=["author"]), BookModel)
    assert_type(sync_iface.get_many([1], load=["author"]), list[BookModel])
    assert_type(sync_iface.find(load=["author"]), list[BookModel])

    async_books = SQLAlchemyAsyncRepository(model_class=BookModel, bind=async_bind)
    assert_type(await async_books.get(1), BookModel)
    assert_type(await async_books.save_many([BookModel()]), list[BookModel])
    async_iface: SQLAlchemyAsyncRepositoryInterface[BookModel] = async_books
    assert_type(await async_iface.save_many([BookModel()]), list[BookModel])
    assert_type(async_books.stream_find(), AsyncGenerator[list[BookModel], None])
    assert_type(async_iface.stream_find(), AsyncGenerator[list[BookModel], None])

    assert_type(await async_iface.get(1, load=["author"]), BookModel)
    assert_type(await async_iface.get_many([1], load=["author"]), list[BookModel])
    assert_type(await async_iface.find(load=["author"]), list[BookModel])

    assert_type(await BookRepository(bind=async_bind).get(1), BookModel)
    # Keyword-only
    await async_books.get(1, ["author"])  # type: ignore[call-arg]

    # A bind of the wrong kind
    SQLAlchemyRepository(model_class=BookModel, bind=async_bind)  # type: ignore[arg-type]
    BookRepository(bind=sync_bind)  # type: ignore[arg-type]
