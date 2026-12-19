# Depend on the repositories you use

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](../migration-v1.md).
///

An application usually declares one unit of work with all its repositories. Domain code doesn't need
all of them: a function that reserves books only needs `books`. Declare that requirement as a protocol,
and the domain depends on what it uses, not on the whole application.

Each layer has one job:

- the **domain** declares the repositories it needs, and never opens a transaction
- the **infrastructure** declares the unit of work, with every repository
- the **application** opens the transaction, and passes it to the domain

## Domain

The domain declares the repositories it needs in a protocol, and accepts any object that has them:

```python
from typing import Protocol

from sqlalchemy_bind_manager.repository import SQLAlchemyAsyncRepositoryInterface


class BookUnavailableError(Exception):
    pass


class BooksUnitOfWork(Protocol):
    @property
    def books(self) -> SQLAlchemyAsyncRepositoryInterface[BookModel]: ...


async def reserve_book(tx: BooksUnitOfWork, book_id: int) -> BookModel:
    book = await tx.books.get(book_id)
    if not book.available:
        raise BookUnavailableError(book_id)
    book.available = False
    return await tx.books.save(book)
```

`reserve_book()` knows nothing about orders, binds or transactions. It saves the book, and whoever opened
the transaction decides when to commit.

/// warning | Declare protocol members as `@property`

A plain attribute in a protocol, `books: SQLAlchemyAsyncRepositoryInterface[BookModel]`, means the
attribute can be assigned. A repository slot is read-only, so mypy rejects the unit of work.
///

To keep the library out of the domain completely, type `books` with your own repository protocol, listing
only the methods you call.

## Infrastructure

The infrastructure declares one unit of work, with every repository of the application:

```python
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, async_repository


class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)
    orders = async_repository(OrderRepository)
```

`AppUnitOfWork` never mentions `BooksUnitOfWork`. It satisfies the protocol because it has a `books`
attribute of the right type, and it satisfies the protocols of other domains the same way.

## Application

The application opens the transaction, and passes `tx` to the domain:

```python
async def checkout(uow: AppUnitOfWork, book_id: int) -> OrderModel:
    async with uow.transaction() as tx:
        book = await reserve_book(tx, book_id)
        return await tx.orders.save(OrderModel(book_id=book.id))
```

The book and the order are committed together when the block ends, or neither is if it raises.

Create `AppUnitOfWork` once, in a module or in your dependency injection container, and pass it where a
transaction is opened:

```python
uow = AppUnitOfWork([sa_manager.get_async_bind()])
```

## Testing the domain

In unit tests, `reserve_book()` accepts any object with a `books` attribute, so it can run without a
database:

```python
class FakeBooksUnitOfWork:
    def __init__(self, books: SQLAlchemyAsyncRepositoryInterface[BookModel]) -> None:
        self.books = books


async def test_unavailable_book_is_refused() -> None:
    books = AsyncMock(spec=SQLAlchemyAsyncRepository)
    books.get.return_value = BookModel(id=1, available=False)

    with pytest.raises(BookUnavailableError):
        await reserve_book(FakeBooksUnitOfWork(books), book_id=1)
```

The code on this page is type-checked with `mypy --strict` in the library's own test suite.
