"""
The v1 examples of docs/migration-v1.md that other pages don't have, checked by
`mypy --strict` (see tox.ini) and run by tests/testing/test_docs.py. Keep them
in sync.
"""

from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Literal, Protocol, Self
from unittest.mock import Mock, create_autospec

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
    SQLAlchemyRepositoryInterface,
)
from sqlalchemy_bind_manager.testing import FakeUnitOfWork
from sqlalchemy_bind_manager.uow import (
    AsyncUnitOfWork,
    RepositorySlot,
    UnitOfWork,
    async_repository,
    repository,
)


class Base(DeclarativeBase):
    pass


class BookModel(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(default="")
    available: Mapped[bool] = mapped_column(default=True)


class AuthorModel(Base):
    __tablename__ = "authors"
    id: Mapped[int] = mapped_column(primary_key=True)
    active: Mapped[bool] = mapped_column(default=False)


class OrderModel(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int]


class DuplicateError(Exception):
    pass


# Step 4. Update the repositories
class BookRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel

    def count(self) -> int:
        with self._use_session() as session:
            stmt = self._count_query(self._find_query())
            total: int = session.execute(stmt).scalar_one()
            return total

    def add_once(self, book: BookModel) -> bool:
        try:
            with self._use_session() as session, session.begin_nested():
                self.save(book)
        except IntegrityError:
            return False
        return True

    def find_after(self, last_id: int, limit: int) -> list[BookModel]:
        limit = min(limit, self._max_query_limit)
        stmt = (
            self._find_query(order_by=["id"]).where(BookModel.id > last_id).limit(limit)
        )
        with self._use_session() as session:
            return list(session.execute(stmt).scalars())

    def delete_all(self) -> int:
        books = self.find()
        self.delete_many(books)
        return len(books)


class Clock:
    pass


class ClockRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel

    def __init__(self, *, uow: UnitOfWork, clock: Clock) -> None:
        super().__init__(uow=uow)
        self.clock = clock


clock = Clock()


# Step 5. Update the units of work you have
class AppUnitOfWork(UnitOfWork):
    books = repository(BookRepository)
    authors = repository(AuthorModel)
    orders = repository(OrderModel)
    timed_books = RepositorySlot(
        lambda uow: ClockRepository(uow=uow, clock=clock), is_async=False
    )

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Generator[Self, None, None]:
        try:
            with super().transaction(read_only=read_only) as active_uow:
                yield active_uow
        except IntegrityError as error:
            raise DuplicateError from error


def delete_all(active_uow: AppUnitOfWork, name: Literal["books"]) -> int:
    deleted: int = getattr(active_uow, name).delete_all()
    return deleted


class OrderService:
    def __init__(self, uow_factory: Callable[[], AppUnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def add_order(self, book_id: int, active_uow: AppUnitOfWork | None = None) -> None:
        with (
            self._uow_factory().transaction()
            if active_uow is None
            else nullcontext(active_uow)
        ) as active_uow:
            active_uow.orders.save(OrderModel(book_id=book_id))


class ActiveBooksUnitOfWork(Protocol):
    @property
    def books(self) -> SQLAlchemyRepositoryInterface[BookModel]: ...


class BooksUnitOfWork(Protocol):
    def transaction(
        self, *, read_only: bool = False
    ) -> AbstractContextManager[ActiveBooksUnitOfWork]: ...


def rename(uow: BooksUnitOfWork, book_id: int, title: str) -> None:
    with uow.transaction() as active_uow:
        active_uow.books.get(book_id).title = title


def run_examples(sa_manager: SQLAlchemyBindManager) -> dict[str, object]:
    bind = sa_manager.get_sync_bind()
    repo = BookRepository(bind=bind)
    done: dict[str, object] = {
        "added": repo.add_once(BookModel(id=1)),
        "added_again": repo.add_once(BookModel(id=1)),
    }
    repo.save_many([BookModel(id=2), BookModel(id=3)])
    done["after"] = [book.id for book in repo.find_after(1, 1)]

    uow = AppUnitOfWork([bind])
    with uow.transaction() as active_uow:
        active_uow.authors.save(AuthorModel(id=1))
        with active_uow.use_session() as session:
            session.execute(update(AuthorModel).values(active=True))

    try:
        with uow.transaction() as active_uow:
            active_uow.books.save(BookModel(id=1))
    except DuplicateError:
        done["translated"] = True

    orders = OrderService(lambda: AppUnitOfWork([bind]))
    orders.add_order(1)
    with uow.transaction() as active_uow:
        orders.add_order(2, active_uow)

    rename(uow, 1, "new")
    with uow.transaction() as active_uow:
        done["title"] = active_uow.books.get(1).title
        done["orders"] = len(active_uow.orders.find())
        done["clock"] = active_uow.timed_books.clock is clock
        done["deleted"] = delete_all(active_uow, "books")
        done["count"] = active_uow.books.count()
    return done


class AsyncBookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def iterate_available(self) -> AsyncGenerator[BookModel, None]:
        stmt = self._find_query({"available": True})
        async for books in self._stream(stmt, batch_size=500):
            for book in books:
                yield book

    async def count(self) -> int:
        async with self._use_session() as session:
            result = await session.execute(self._count_query(self._find_query()))
            total: int = result.scalar_one()
            return total


async def test_method_with_a_mocked_session() -> None:
    session = create_autospec(AsyncSession, instance=True)
    session.execute.return_value = Mock()
    session.execute.return_value.scalar_one.return_value = 3
    active_uow = create_autospec(AsyncUnitOfWork, instance=True)
    active_uow.use_session.return_value.__aenter__.return_value = session

    assert await AsyncBookRepository(uow=active_uow).count() == 3


# Lock a row
class LockingBookRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel

    def get_locked(self, book_id: int) -> BookModel:
        stmt = (
            select(BookModel)
            .where(BookModel.id == book_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        with self._use_session() as session:
            return session.execute(stmt).scalar_one()


# Step 7. Move one service at a time
class AsyncAppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)
    orders = async_repository(OrderModel)


class RepositoriesCheckoutService:
    def __init__(
        self,
        books: SQLAlchemyAsyncRepository[BookModel],
        orders: SQLAlchemyAsyncRepository[OrderModel],
    ) -> None:
        self._books = books
        self._orders = orders

    async def checkout(self, book_id: int) -> OrderModel:
        book = await self._books.get(book_id)
        book.available = False
        await self._books.save(book)
        return await self._orders.save(OrderModel(book_id=book_id))


class CheckoutService:
    def __init__(self, uow: AsyncAppUnitOfWork) -> None:
        self._uow = uow

    async def checkout(self, book_id: int) -> OrderModel:
        async with self._uow.transaction() as active_uow:
            book = await active_uow.books.get(book_id)
            book.available = False
            await active_uow.books.save(book)
            return await active_uow.orders.save(OrderModel(book_id=book_id))


async def test_checkout() -> None:
    fake = FakeUnitOfWork(AsyncAppUnitOfWork)
    book = BookModel(id=1, available=True)
    fake.repos.books.get.return_value = book

    await CheckoutService(fake.uow).checkout(book_id=1)

    assert not book.available
    fake.repos.books.save.assert_awaited_once_with(book)
    assert fake.commits == 1
