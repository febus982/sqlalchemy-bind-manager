"""
Typing cases for repositories built with a bind, checked by `mypy --strict`
(see tox.ini). Not collected by pytest: nothing here runs.
"""

from typing import assert_type

from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)


class Base(DeclarativeBase):
    pass


class BookModel(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)


class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel


async def check(manager: SQLAlchemyBindManager) -> None:
    sync_bind = manager.get_sync_bind()
    async_bind = manager.get_async_bind()

    books = SQLAlchemyRepository(model_class=BookModel, bind=sync_bind)
    assert_type(books.get(1), BookModel)

    async_books = SQLAlchemyAsyncRepository(model_class=BookModel, bind=async_bind)
    assert_type(await async_books.get(1), BookModel)

    assert_type(await BookRepository(bind=async_bind).get(1), BookModel)

    async with BookRepository(bind=async_bind)._transaction() as bound:
        assert_type(bound, BookRepository)
    with books._transaction(read_only=True) as sync_bound:
        assert_type(sync_bound, SQLAlchemyRepository[BookModel])

    # A bind of the wrong kind
    SQLAlchemyRepository(model_class=BookModel, bind=async_bind)  # type: ignore[arg-type]
    BookRepository(bind=sync_bind)  # type: ignore[arg-type]
