"""
The examples of docs/repository/streaming.md, checked by `mypy --strict` (see
tox.ini) and run by tests/testing/test_docs.py. Keep them in sync.
"""

from contextlib import aclosing

from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager
from sqlalchemy_bind_manager.repository import (
    CursorReference,
    SQLAlchemyAsyncRepository,
)
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, async_repository


class Base(DeclarativeBase):
    pass


class BookModel(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int]
    title: Mapped[str]


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)


class SearchIndex:
    def __init__(self) -> None:
        self.batches: list[int] = []

    async def add_many(self, books: list[BookModel]) -> None:
        self.batches.append(len(books))


async def titles(uow: AppUnitOfWork) -> set[str]:
    found: set[str] = set()
    async with uow.transaction(read_only=True) as active_uow:
        async for books in active_uow.books.stream_find():
            for book in books:
                found.add(book.title)
    return found


async def run_examples(sa_manager: SQLAlchemyBindManager) -> None:
    uow = AppUnitOfWork([sa_manager.get_async_bind()])
    async with uow.transaction() as active_uow:
        await active_uow.books.save_many(
            [BookModel(author_id=1, title=" Dune ") for _ in range(120)]
        )

    # Stream models
    search_index = SearchIndex()
    async with uow.transaction(read_only=True) as active_uow:
        async for books in active_uow.books.stream_find(
            search_params={"author_id": 1}, order_by=["id"], batch_size=50
        ):
            await search_index.add_many(books)
    assert search_index.batches == [50, 50, 20]
    assert await titles(uow) == {" Dune "}

    # Change the models you stream
    async with uow.transaction() as active_uow:
        async for books in active_uow.books.stream_find(
            order_by=["id"], batch_size=1000
        ):
            for book in books:
                book.title = book.title.strip()
            await active_uow.books.save_many(books)
    assert await titles(uow) == {"Dune"}

    # A transaction for each page
    pages = 0
    cursor: CursorReference[int] | None = None
    while True:
        async with uow.transaction() as active_uow:
            page = await active_uow.books.cursor_paginated_find(
                50, cursor_reference=cursor
            )
            for book in page.items:
                book.title = book.title.upper()
        pages += 1
        cursor = page.page_info.end_cursor
        if not page.page_info.has_next_page:
            break
    assert pages == 3
    assert await titles(uow) == {"DUNE"}

    # Repositories built with a bind
    bind = sa_manager.get_async_bind()
    repository = SQLAlchemyAsyncRepository(model_class=BookModel, bind=bind)
    async with aclosing(repository.stream_find()) as stream:
        async for batch in stream:
            assert len(batch) == 100
            break
