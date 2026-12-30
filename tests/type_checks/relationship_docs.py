"""
The examples of docs/repository/relationships.md, checked by `mypy --strict`
(see tox.ini) and run by tests/testing/test_docs.py. Keep them in sync.
"""

import pytest
from sqlalchemy import ForeignKey
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    WriteOnlyMapped,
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


class BookModel(Base):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("authors.id"))

    author: Mapped[AuthorModel] = relationship(lazy="joined")
    tags: Mapped[list[TagModel]] = relationship(lazy="raise")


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


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)
    readers = async_repository(ReaderRepository)


async def run_examples(sa_manager: SQLAlchemyBindManager) -> None:
    uow = AppUnitOfWork([sa_manager.get_async_bind()])
    async with uow.transaction() as active_uow:
        author = AuthorModel(publisher=PublisherModel(name="Ace"))
        tags = [TagModel(active=True), TagModel(active=False)]
        await active_uow.books.save(BookModel(id=1, author=author, tags=tags))
        reader = ReaderModel(id=1)
        reader.loans.add_all([LoanModel() for _ in range(12)])
        await active_uow.readers.save(reader)

    # Load what you need
    async with uow.transaction(read_only=True) as active_uow:
        book = await active_uow.books.get(1, load=["author.publisher", "tags"])
    assert book.author.publisher.name == "Ace"
    assert len(book.tags) == 2

    # Asynchronous repositories. The author is there without `load`
    async with uow.transaction() as active_uow:
        book = await active_uow.books.get(1)
        publisher = await book.author.awaitable_attrs.publisher
        assert publisher.name == "Ace"
        with pytest.raises(InvalidRequestError, match="lazy='raise'"):
            len(book.tags)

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
