"""
The examples of docs/testing.md, checked by `mypy --strict` (see tox.ini)
and run by tests/testing/test_docs.py. Keep both in sync.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager.repository import SQLAlchemyAsyncRepository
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


class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def find_available(self) -> list[BookModel]:
        return await self.find(search_params={"available": True})


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)
    orders = async_repository(OrderModel)


class Mailer:
    async def send_confirmation(self, order: OrderModel) -> None: ...


# Code that opens transactions
class CheckoutService:
    def __init__(self, uow: AppUnitOfWork, mailer: Mailer) -> None:
        self._uow = uow
        self._mailer = mailer

    async def checkout(self, book_id: int) -> OrderModel:
        async with self._uow.transaction() as active_uow:
            book = await active_uow.books.get(book_id)
            book.available = False
            await active_uow.books.save(book)
            order = OrderModel(book_id=book_id)
            await active_uow.orders.save(order)
            active_uow.after_commit(lambda: self._mailer.send_confirmation(order))
        return order


async def test_checkout_commits_and_confirms() -> None:
    fake = FakeUnitOfWork(AppUnitOfWork)
    book = BookModel(id=1, available=True)
    fake.repos.books.get.return_value = book
    mailer = create_autospec(Mailer, instance=True)

    order = await CheckoutService(fake.uow, mailer).checkout(book_id=1)

    assert not book.available
    fake.repos.books.save.assert_awaited_once_with(book)
    fake.repos.orders.save.assert_awaited_once_with(order)
    mailer.send_confirmation.assert_awaited_once_with(order)
    assert fake.commits == 1


def own_stand_in(my_books: BookRepository) -> None:
    FakeUnitOfWork(AppUnitOfWork, books=my_books)


# Code that reads or writes a single repository
class BookCatalog:
    def __init__(self, uow: AppUnitOfWork) -> None:
        self._uow = uow

    async def available_count(self) -> int:
        async with self._uow.transaction(read_only=True) as active_uow:
            return len(await active_uow.books.find_available())


async def test_available_count_reads_only() -> None:
    fake = FakeUnitOfWork(AppUnitOfWork)
    fake.repos.books.find_available.return_value = [BookModel(id=1), BookModel(id=2)]

    assert await BookCatalog(fake.uow).available_count() == 2
    assert (fake.commits, fake.rollbacks) == (0, 1)


# Code that receives a repository
class BookCounter:
    def __init__(self, books: BookRepository) -> None:
        self._books = books

    async def available_count(self) -> int:
        return len(await self._books.find_available())


def make_counter(sa_manager: SQLAlchemyBindManager) -> BookCounter:
    return BookCounter(BookRepository(bind=sa_manager.get_async_bind()))


async def test_available_count() -> None:
    books = create_autospec(BookRepository, instance=True)
    books.find_available.return_value = [BookModel(id=1), BookModel(id=2)]

    assert await BookCounter(books).available_count() == 2


# Repositories and SQL
class BooksUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)


@pytest.fixture
async def books_uow(tmp_path: Path) -> AsyncIterator[BooksUnitOfWork]:
    config = SQLAlchemyConfig(
        engine_url=f"sqlite+aiosqlite:///{tmp_path}/test.db", async_engine=True
    )
    async with SQLAlchemyBindManager(config) as sa_manager:
        bind = sa_manager.get_async_bind()
        async with bind.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield BooksUnitOfWork([bind])


async def test_find_available(books_uow: BooksUnitOfWork) -> None:
    async with books_uow.transaction() as active_uow:
        await active_uow.books.save_many(
            [BookModel(id=1, available=True), BookModel(id=2, available=False)]
        )
        available = await active_uow.books.find_available()

    assert [book.id for book in available] == [1]
