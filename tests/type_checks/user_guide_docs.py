"""
The examples of docs/repository/uow.md and docs/repository/custom.md, checked
by `mypy --strict` (see tox.ini) and run by tests/testing/test_docs.py. Keep
them in sync.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from datetime import datetime
from typing import Protocol

from sqlalchemy import ForeignKey, func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    selectinload,
)

from sqlalchemy_bind_manager import SQLAlchemyBindManager
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyAsyncRepositoryInterface,
)
from sqlalchemy_bind_manager.uow import (
    AsyncUnitOfWork,
    RepositorySlot,
    async_repository,
)


class Base(DeclarativeBase):
    pass


class AuthorModel(Base):
    __tablename__ = "authors"
    id: Mapped[int] = mapped_column(primary_key=True)
    active: Mapped[bool] = mapped_column(default=False)


class CopyModel(Base):
    __tablename__ = "copies"
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    available: Mapped[bool]


class BookModel(Base):
    __tablename__ = "books"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(default="")
    available: Mapped[bool] = mapped_column(default=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("authors.id"))
    author: Mapped[AuthorModel | None] = relationship()
    copies: Mapped[list[CopyModel]] = relationship()
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )


class OrderModel(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int]
    status: Mapped[str] = mapped_column(default="new")


class AuditModel(Base):
    __tablename__ = "audit"
    id: Mapped[int] = mapped_column(primary_key=True)


class Clock:
    def now(self) -> datetime:
        return datetime.now()


clock = Clock()


# docs/repository/custom.md
class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def find_available(self) -> list[BookModel]:
        return await self.find(search_params={"available": True})

    async def get_with_author(self, book_id: int) -> BookModel:
        return await self.get(book_id, load=["author"])

    async def find_with_available_copies(self) -> list[BookModel]:
        copies = selectinload(BookModel.copies.and_(CopyModel.available))
        stmt = self._find_query({"available": True}).options(copies)
        async with self._use_session() as session:
            return list((await session.execute(stmt)).scalars().unique())

    async def rename(self, book_id: int, title: str) -> BookModel:
        book = await self.get(book_id)
        book.title = title
        return await self.save(book)

    async def stream_available(self) -> AsyncGenerator[list[BookModel], None]:
        stmt = self._find_query({"available": True})
        async for books in self._stream(stmt, batch_size=500):
            yield books


class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel

    def __init__(self, *, uow: AsyncUnitOfWork, clock: Clock) -> None:
        super().__init__(uow=uow)
        self._clock = clock

    async def archive(self, order: OrderModel) -> None:
        self._fail_if_invalid_models([order])
        order.status = "archived"
        async with self._use_session() as session:
            await session.flush()


class BookRepositoryInterface(SQLAlchemyAsyncRepositoryInterface[BookModel], Protocol):
    async def find_available(self) -> list[BookModel]: ...


# docs/repository/uow.md
def build_orders(uow: AsyncUnitOfWork) -> OrderRepository:
    return OrderRepository(uow=uow, clock=clock)


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)
    orders = RepositorySlot(build_orders, is_async=True)
    authors = async_repository(AuthorModel)
    audit = async_repository(AuditModel)


class SlowBookRepository(BookRepository):
    _max_query_limit = 5


class TestUnitOfWork(AppUnitOfWork):
    books = async_repository(SlowBookRepository)


def needs_interface(books: BookRepositoryInterface) -> None: ...


async def run_examples(sa_manager: SQLAlchemyBindManager) -> list[str]:
    """Runs the examples of both pages, and returns what they did."""
    done: list[str] = []
    uow = AppUnitOfWork([sa_manager.get_async_bind()])

    async with uow.transaction() as active_uow:
        await active_uow.authors.save(AuthorModel(id=1))
        copies = [CopyModel(available=True), CopyModel(available=False)]
        await active_uow.books.save(
            BookModel(id=1, title="Dune", author_id=1, copies=copies)
        )
        needs_interface(active_uow.books)

    sent: list[OrderModel] = []
    recorded: list[OrderModel] = []

    async def send_confirmation(order: OrderModel) -> None:
        sent.append(order)

    hook: Callable[[OrderModel], Awaitable[None]] = send_confirmation

    # Run a transaction, and after-commit hooks
    async with uow.transaction() as active_uow:
        book = await active_uow.books.get(1)
        book.available = False
        await active_uow.books.save(book)
        order = await active_uow.orders.save(OrderModel(book_id=book.id))
        active_uow.after_commit(lambda: hook(order))
        active_uow.after_commit(lambda: recorded.append(order))
    assert sent == [order]
    assert recorded == [order]
    done.append("transaction")

    # Read-only transactions
    async with uow.transaction(read_only=True) as active_uow:
        available = await active_uow.books.find(search_params={"available": True})
        assert available == []
        assert await active_uow.books.find_available() == []

    # Savepoints
    async with uow.transaction() as active_uow:
        await active_uow.audit.save(AuditModel(id=1))
    async with uow.transaction() as active_uow:
        await active_uow.orders.save(OrderModel(book_id=1))
        try:
            async with active_uow.savepoint():
                await active_uow.audit.save(AuditModel(id=1))
        except IntegrityError:
            done.append("savepoint")

    # Run your own SQL
    async with uow.transaction() as active_uow:
        async with active_uow.use_session() as session:
            await session.execute(update(AuthorModel).values(active=True))

    # Concurrency
    async def load(book_id: int) -> BookModel:
        async with uow.transaction(read_only=True) as active_uow:
            return await active_uow.books.get(book_id)

    loaded = await asyncio.gather(load(1), load(1))
    assert [b.id for b in loaded] == [1, 1]

    # Custom repositories
    async with uow.transaction() as active_uow:
        renamed = await active_uow.books.rename(1, "Dune Messiah")
        with_author = await active_uow.books.get_with_author(1)
        assert with_author.author is not None
        await active_uow.orders.archive(order)
        renamed.available = True
    async with uow.transaction(read_only=True) as active_uow:
        [with_copies] = await active_uow.books.find_with_available_copies()
    assert [copy.available for copy in with_copies.copies] == [True]
    assert renamed.updated_at is not None  # eager_defaults loaded it

    # Streams
    titles: list[str] = []
    async with uow.transaction(read_only=True) as active_uow:
        async for books in active_uow.books.stream_available():
            titles += [book.title for book in books]
        async for books in active_uow.books.stream_find(
            search_params={"author_id": 1}, order_by=["id"], batch_size=1000
        ):
            titles += [book.title for book in books]
    async with aclosing(
        BookRepository(bind=sa_manager.get_async_bind()).stream_find()
    ) as stream:
        async for books in stream:
            titles += [book.title for book in books]
            break
    assert titles == ["Dune Messiah"] * 3
    done.append("custom")

    test_uow = TestUnitOfWork([sa_manager.get_async_bind()])
    async with test_uow.transaction(read_only=True) as active_uow:
        assert type(active_uow.books) is SlowBookRepository

    return done
