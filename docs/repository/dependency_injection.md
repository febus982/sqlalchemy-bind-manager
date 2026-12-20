# Depend on the repositories you use

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](../migration-v1.md).
///

An application usually declares one unit of work with all its repositories. Domain code doesn't need
all of them: a function that reserves books only needs `books`. Declare that requirement as a protocol,
and the domain depends on what it uses, not on the whole application.

## Declare the unit of work

The infrastructure declares one unit of work, with every repository of the application:

```python
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, async_repository


class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)
    orders = async_repository(OrderRepository)
```

Create it once, in a module or in your dependency injection container:

```python
uow = AppUnitOfWork([sa_manager.get_async_bind()])
```

## Declare what the domain uses

The domain declares the repositories it needs in a protocol, and accepts any object that has them:

```python
from typing import Protocol

from sqlalchemy_bind_manager.repository import SQLAlchemyAsyncRepositoryInterface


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
```

`AppUnitOfWork` never mentions `BooksUnitOfWork`. It satisfies the protocol because it has a `books`
attribute of the right type, and it satisfies the protocols of other domains the same way.

/// warning | Declare protocol members as `@property`

A plain attribute in a protocol, `books: SQLAlchemyAsyncRepositoryInterface[BookModel]`, means the
attribute can be assigned. A repository slot is read-only, so mypy rejects the unit of work.
///

To keep the library out of the domain completely, type `books` with your own repository protocol, listing
only the methods you call.

## Choose who opens the transaction

The protocols work wherever the transaction is opened, so this is a design choice, not a rule of the
library.

As a starting point, keep each transaction short: it holds a database connection from the first query
until it ends. Do slow work, such as calls to other services, before or after the block. Your requirements
can change where it starts and ends, for example when several operations must commit together.

Choose for each use case:

| The transaction is opened by | Use it when |
|---|---|
| the caller, which passes `active_uow` to the domain | several domain operations must commit together |
| the domain, which receives the unit of work | the domain operation is a complete unit of work by itself |

Both can live in the same application: `reserve_book()` above runs inside a transaction opened by either.

### The caller opens it

The caller opens the transaction, and passes `active_uow` to the domain functions it combines:

```python
async def checkout(uow: AppUnitOfWork, book_id: int) -> OrderModel:
    async with uow.transaction() as active_uow:
        book = await reserve_book(active_uow, book_id)
        return await active_uow.orders.save(OrderModel(book_id=book.id))
```

The book and the order are committed together when the block ends, or neither is if it raises.
`reserve_book()` saves the book, and leaves the commit to whoever opened the transaction.

### The domain opens it

The domain receives the unit of work, and declares the `transaction()` method it needs in a protocol.
The transaction yields an object with the repositories the domain uses:

```python
from contextlib import AbstractAsyncContextManager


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
```

The infrastructure passes the whole unit of work, `BookService(uow)`, and the service decides where each
transaction starts and ends.

/// warning | Don't open a transaction inside another one

Calling `BookService.reserve()` inside an open transaction of the same unit of work raises
`TransactionAlreadyActiveError`, because each transaction has its own session and they would commit
separately. To run it as part of a larger transaction, call `reserve_book(active_uow, ...)` with the caller's
`active_uow` instead.
///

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

### Code that opens transactions

`BookService` opens its own transactions, so its tests need something with a `transaction()` method.
`FakeUnitOfWork`, from `sqlalchemy_bind_manager.testing`, builds one from the application's unit of
work, with no database and no patching:

```python
from sqlalchemy_bind_manager.testing import FakeUnitOfWork


async def test_reserve_commits() -> None:
    fake = FakeUnitOfWork(AppUnitOfWork)
    book = BookModel(id=1, available=True)
    fake.repos.books.get.return_value = book

    await BookService(fake.uow).reserve(book_id=1)

    assert not book.available
    fake.repos.books.save.assert_awaited_once_with(book)
    assert fake.commits == 1
```

- `fake.uow` is typed as `AppUnitOfWork`, so it can be passed wherever the application's unit of work is
  expected.
- `fake.repos.books` is the stand-in for the `books` slot: by default a mock built with `create_autospec`
  from the class the slot declares, so a misspelled method or a wrong call signature raises. `fake.repos` is
  typed as `Any`, so mock attributes such as `get.return_value` type check. Every return value is set by
  the test, `save()` included: the real one can populate primary keys and defaults, so the mock doesn't
  guess.
- To use your own stand-in, pass it by slot name: `FakeUnitOfWork(AppUnitOfWork, books=my_books)`.
  This is required for a `RepositorySlot` built by a custom factory, whose class is not known.
- `fake.commits` and `fake.rollbacks` count how the transactions ended. A read-only transaction ends
  with a rollback.

`fake.uow` runs the real `transaction()`, `savepoint()` and `after_commit()` code, so after-commit hooks,
nesting errors and read-only rules behave as in production. The unit of work's `__init__` is not called,
so attributes set by a custom `__init__` are missing. The same class fakes a synchronous `UnitOfWork`.

### Code that receives a repository

Code that receives a repository, such as one built with a bind, is tested with a mock of that repository.
Build it with `create_autospec` from the standard library, as the fake unit of work does for its slots:

```python
from unittest.mock import create_autospec


class BookCatalog:
    def __init__(self, books: SQLAlchemyAsyncRepositoryInterface[BookModel]) -> None:
        self._books = books

    async def is_available(self, book_id: int) -> bool:
        book = await self._books.get(book_id)
        return book.available


catalog = BookCatalog(
    SQLAlchemyAsyncRepository(model_class=BookModel, bind=sa_manager.get_async_bind())
)


async def test_reserved_book_is_unavailable() -> None:
    books = create_autospec(SQLAlchemyAsyncRepository, instance=True)
    books.get.return_value = BookModel(id=1, available=False)

    assert not await BookCatalog(books).is_available(book_id=1)
    books.get.assert_awaited_once_with(1)
```

`instance=True` mocks an object of the class rather than the class itself. The mock has the methods of the
class with their signatures, so a misspelled method or a wrong call signature raises, and async methods
return awaitables. Pass a custom repository class to mock its own methods too:
`create_autospec(OrderRepository, instance=True)`.

/// warning | What the fakes can't tell you

Anything that depends on a real session is not reproduced: constraints, generated primary keys, queries,
and writes refused in a read-only transaction. `active_uow.use_session()` raises `NotImplementedError`.
Test that code, and your repositories, with a real unit of work or bind and a test database.
///

The code on this page is type-checked with `mypy --strict` in the library's own test suite.
