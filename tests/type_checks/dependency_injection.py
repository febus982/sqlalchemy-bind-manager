"""
The example of docs/repository/dependency_injection.md, checked by
`mypy --strict` (see tox.ini). Keep both in sync.
"""

from contextlib import AbstractAsyncContextManager
from typing import Protocol
from unittest.mock import AsyncMock, create_autospec

import pytest
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyAsyncRepositoryInterface,
)
from sqlalchemy_bind_manager.testing import FakeUnitOfWork
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, async_repository


class Base(DeclarativeBase):
    pass


class BookModel(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)
    available: Mapped[bool] = mapped_column(default=True)


class OrderModel(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int]


class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel


# Domain: declares only what it uses
class BookUnavailableError(Exception):
    pass


class BooksUnitOfWork(Protocol):
    @property
    def books(self) -> SQLAlchemyAsyncRepositoryInterface[BookModel]: ...


async def reserve_book(active_uow: BooksUnitOfWork, book_id: int) -> BookModel:
    book = await active_uow.books.get(book_id)
    if not book.available:
        raise BookUnavailableError(book_id)
    book.available = False
    return await active_uow.books.save(book)


# Domain, opening its own transaction
class BooksTransactions(Protocol):
    def transaction(
        self, *, read_only: bool = False
    ) -> AbstractAsyncContextManager[BooksUnitOfWork]: ...


class BookService:
    def __init__(self, uow: BooksTransactions) -> None:
        self._uow = uow

    async def reserve(self, book_id: int) -> BookModel:
        async with self._uow.transaction() as active_uow:
            return await reserve_book(active_uow, book_id)

    async def is_available(self, book_id: int) -> bool:
        async with self._uow.transaction(read_only=True) as active_uow:
            book = await active_uow.books.get(book_id)
            return book.available


# Infrastructure: one unit of work with every repository
class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)
    orders = async_repository(OrderRepository)


# Application: opens the transaction and passes it down
async def checkout(uow: AppUnitOfWork, book_id: int) -> OrderModel:
    async with uow.transaction() as active_uow:
        book = await reserve_book(active_uow, book_id)
        return await active_uow.orders.save(OrderModel(book_id=book.id))


def make_service(uow: AppUnitOfWork) -> BookService:
    return BookService(uow)


# Testing the domain without a database
class FakeBooksUnitOfWork:
    def __init__(self, books: SQLAlchemyAsyncRepositoryInterface[BookModel]) -> None:
        self.books = books


async def test_unavailable_book_is_refused() -> None:
    books = AsyncMock(spec=SQLAlchemyAsyncRepository)
    books.get.return_value = BookModel(id=1, available=False)

    with pytest.raises(BookUnavailableError):
        await reserve_book(FakeBooksUnitOfWork(books), book_id=1)


async def test_reserve_commits() -> None:
    fake = FakeUnitOfWork(AppUnitOfWork)
    book = BookModel(id=1, available=True)
    fake.repos.books.get.return_value = book

    await BookService(fake.uow).reserve(book_id=1)

    assert not book.available
    fake.repos.books.save.assert_awaited_once_with(book)
    assert fake.commits == 1


# Code that receives a repository, built with a bind in production
class BookCatalog:
    def __init__(self, books: SQLAlchemyAsyncRepositoryInterface[BookModel]) -> None:
        self._books = books

    async def is_available(self, book_id: int) -> bool:
        book = await self._books.get(book_id)
        return book.available


def make_catalog(sa_manager: SQLAlchemyBindManager) -> BookCatalog:
    return BookCatalog(
        SQLAlchemyAsyncRepository(
            model_class=BookModel, bind=sa_manager.get_async_bind()
        )
    )


async def test_reserved_book_is_unavailable() -> None:
    books = create_autospec(SQLAlchemyAsyncRepository, instance=True)
    books.get.return_value = BookModel(id=1, available=False)

    assert not await BookCatalog(books).is_available(book_id=1)
    books.get.assert_awaited_once_with(1)
