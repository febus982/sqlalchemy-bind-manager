"""
The examples of docs/repository/relationships.md, checked by `mypy --strict`
(see tox.ini) and run by tests/testing/test_docs.py. Keep them in sync.
"""

from datetime import datetime

import pytest
from sqlalchemy import ForeignKey, ScalarSelect, and_, select
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    WriteOnlyMapped,
    aliased,
    mapped_column,
    relationship,
    selectinload,
)

from sqlalchemy_bind_manager import SQLAlchemyBindManager
from sqlalchemy_bind_manager.exceptions import InvalidConfigError
from sqlalchemy_bind_manager.repository import SQLAlchemyAsyncRepository
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, async_repository


class Base(AsyncAttrs, DeclarativeBase):
    pass


class PublisherModel(Base):
    __tablename__ = "publishers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


class AuthorModel(Base):
    __tablename__ = "authors"
    id: Mapped[int] = mapped_column(primary_key=True)
    publisher_id: Mapped[int] = mapped_column(ForeignKey("publishers.id"))
    publisher: Mapped[PublisherModel] = relationship()


class TagModel(Base):
    __tablename__ = "tags"
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    active: Mapped[bool]


class ReviewModel(Base):
    __tablename__ = "reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))


class BookModel(Base):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("authors.id"))

    author: Mapped[AuthorModel] = relationship(lazy="joined")
    tags: Mapped[list[TagModel]] = relationship(lazy="selectin")
    reviews: Mapped[list[ReviewModel]] = relationship()


class OrderModel(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    created_at: Mapped[datetime]


def latest_order_id() -> ScalarSelect[int]:
    newest = aliased(OrderModel)
    return (
        select(newest.id)
        .where(newest.customer_id == CustomerModel.id)
        .order_by(newest.created_at.desc(), newest.id.desc())
        .limit(1)
        .correlate(CustomerModel)
        .scalar_subquery()
    )


class CustomerModel(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(primary_key=True)

    latest_order: Mapped[OrderModel | None] = relationship(
        primaryjoin=lambda: and_(
            OrderModel.customer_id == CustomerModel.id,
            OrderModel.id == latest_order_id(),
        ),
        lazy="joined",
        viewonly=True,
    )


class ProfileModel(Base):
    __tablename__ = "profiles"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)


class UserModel(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    profile: Mapped[ProfileModel | None] = relationship(
        info={"bind_manager.load_strategy": "joined"}
    )


class LoanModel(Base):
    __tablename__ = "loans"
    id: Mapped[int] = mapped_column(primary_key=True)
    reader_id: Mapped[int] = mapped_column(ForeignKey("readers.id"))


class ReaderModel(Base):
    __tablename__ = "readers"

    id: Mapped[int] = mapped_column(primary_key=True)
    loans: WriteOnlyMapped[LoanModel] = relationship()


class ReaderRepository(SQLAlchemyAsyncRepository[ReaderModel]):
    _model = ReaderModel

    async def latest_loans(self, reader: ReaderModel) -> list[LoanModel]:
        stmt = reader.loans.select().order_by(LoanModel.id.desc()).limit(10)
        async with self._use_session() as session:
            return list(await session.scalars(stmt))


class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def get_with_active_tags(self, book_id: int) -> BookModel:
        active_tags = selectinload(BookModel.tags.and_(TagModel.active))
        stmt = self._find_query({"id": book_id}).options(active_tags)
        async with self._use_session() as session:
            book: BookModel = (await session.execute(stmt)).scalar_one()
        return book


class CustomerRepository(SQLAlchemyAsyncRepository[CustomerModel]):
    _model = CustomerModel


class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel


class UserRepository(SQLAlchemyAsyncRepository[UserModel]):
    _model = UserModel


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)
    readers = async_repository(ReaderRepository)
    customers = async_repository(CustomerRepository)
    orders = async_repository(OrderRepository)
    users = async_repository(UserRepository)


async def run_examples(sa_manager: SQLAlchemyBindManager) -> None:
    uow = AppUnitOfWork([sa_manager.get_async_bind()])
    async with uow.transaction() as active_uow:
        author = AuthorModel(publisher=PublisherModel(name="Ace"))
        tags = [TagModel(active=True), TagModel(active=False)]
        book = BookModel(id=1, author=author, tags=tags, reviews=[ReviewModel()])
        await active_uow.books.save(book)
        reader = ReaderModel(id=1)
        reader.loans.add_all([LoanModel() for _ in range(12)])
        await active_uow.readers.save(reader)

    # Define eager loading in the relationship
    async with uow.transaction(read_only=True) as active_uow:
        book = await active_uow.books.get(1)
    assert book.author.id == 1
    assert len(book.tags) == 2

    # The latest one of many. Customer 1 has the newest order first
    async with uow.transaction() as active_uow:
        await active_uow.customers.save_many([CustomerModel(id=n) for n in (1, 2)])
        await active_uow.orders.save_many(
            OrderModel(id=n, customer_id=customer, created_at=datetime(2026, 1, day))
            for n, customer, day in [(1, 1, 9), (2, 1, 2), (3, 1, 3), (4, 2, 4)]
        )
    async with uow.transaction(read_only=True) as active_uow:
        page = await active_uow.customers.paginated_find(
            items_per_page=2, page=1, order_by=["id"]
        )
    latest = [customer.latest_order for customer in page.items]
    assert [order and order.id for order in latest] == [1, 4]

    # Load more with `load=`
    async with uow.transaction(read_only=True) as active_uow:
        book = await active_uow.books.get(1, load=["author.publisher", "reviews"])
    assert book.author.publisher.name == "Ace"
    assert len(book.reviews) == 1

    # Choose how `load=` loads a relationship
    async with uow.transaction() as active_uow:
        await active_uow.users.save(UserModel(id=1, profile=ProfileModel()))
    async with uow.transaction(read_only=True) as active_uow:
        user = await active_uow.users.get(1, load=["profile"])
    assert user.profile is not None

    # Asynchronous repositories
    async with uow.transaction() as active_uow:
        book = await active_uow.books.get(1)
        reviews = await book.awaitable_attrs.reviews
        assert len(reviews) == 1

    # Collections too large to load
    async with uow.transaction(read_only=True) as active_uow:
        reader = await active_uow.readers.get(1)
        assert len(await active_uow.readers.latest_loans(reader)) == 10
        with pytest.raises(InvalidConfigError):
            await active_uow.readers.get(1, load=["loans"])

    # What needs a custom method
    async with uow.transaction(read_only=True) as active_uow:
        book = await active_uow.books.get_with_active_tags(1)
        assert [tag.active for tag in book.tags] == [True]
