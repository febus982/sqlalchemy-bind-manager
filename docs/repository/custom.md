# Custom repositories

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](../migration-v1.md).
///

Extend `SQLAlchemyRepository` or `SQLAlchemyAsyncRepository` to add methods, and declare the subclass on your unit of
work:

```python
from sqlalchemy.orm import selectinload

from sqlalchemy_bind_manager.repository import SQLAlchemyAsyncRepository
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, async_repository


class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def find_available(self) -> list[BookModel]:
        return await self.find(search_params={"available": True})

    async def get_with_author(self, book_id: int) -> BookModel:
        stmt = self._find_query({"id": book_id}).options(selectinload(BookModel.author))
        async with self._get_session() as session:
            book: BookModel = (await session.execute(stmt)).scalar_one()
        return book


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)
```

`active_uow.books` is typed as `BookRepository`, so the custom methods type check:

```python
async with uow.transaction(read_only=True) as active_uow:
    available = await active_uow.books.find_available()
```

## What a method can use

These members are the supported API for subclasses. Everything else is internal, and may change without notice.

| Member | Purpose |
|---|---|
| `self._get_session()` | a context manager that yields the session of the transaction |
| `self._model` | the mapped class, which the subclass must set |
| `self._max_query_limit` | the maximum page size of paginated queries, 50 by default, which you can override |
| `self._find_query(search_params, order_by)` | build a filtered and ordered `Select` |
| `self._paginate_query_by_page(stmt, page, items_per_page)` | add offset pagination to a query |
| `self._cursor_paginated_query(...)` | add cursor pagination to a query |
| `self._count_query(stmt)` | wrap a query in a count |
| `self._model_pk()` | the name of the primary key column |
| `self._fail_if_invalid_models(objects)` | refuse models of another class |

A method that writes calls `session.flush()` inside its block, as `save()` does, so that errors are raised by the
call:

```python
class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel

    async def archive(self, order: OrderModel) -> None:
        self._fail_if_invalid_models([order])
        order.status = "archived"
        async with self._get_session() as session:
            await session.flush()
```

Never begin, commit, roll back or close the session: the unit of work does it. In a read-only transaction, the flush
raises `ReadOnlyTransactionError`.

## Methods share the transaction

A method can call the other methods of the repository on `self`. They run in the same transaction:

```python
class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def rename(self, book_id: int, title: str) -> BookModel:
        book = await self.get(book_id)
        book.title = title
        return await self.save(book)
```

In a unit of work, that is the transaction of the block. A [repository built with a bind](usage.md#repositories-built-with-a-bind)
runs each call of a public method in a transaction of its own, so `rename()` commits once, or rolls back both calls
if one fails.

To support both, the methods must match the kind of repository:

* Every public method of an async repository must be async, a coroutine or an async generator. Every public method of
  a sync repository must be sync. Defining one of the wrong kind raises a `TypeError` that names it.
* Methods whose names start with `_` can be of either kind, such as a sync helper that builds a query in an async
  repository.

## Constructor arguments

A subclass that overrides `__init__` must accept the active unit of work as the `uow` keyword and pass it on, because
slots build repositories with `uow=`:

```python
class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel

    def __init__(self, *, uow: AsyncUnitOfWork, clock: Clock) -> None:
        super().__init__(uow=uow)
        self._clock = clock
```

If the repository is also built with a bind, accept `bind=` too, and pass on whichever of the two it receives.

Declare it on the unit of work with a factory, which receives the active unit of work:

```python
def build_orders(uow: AsyncUnitOfWork) -> OrderRepository:
    return OrderRepository(uow=uow, clock=clock)


class AppUnitOfWork(AsyncUnitOfWork):
    orders = RepositorySlot(build_orders, is_async=True)
```

## Methods that yield results

Never `yield` inside `self._get_session()`. A generator pauses at each `yield`, and the transaction stays marked
as in use while nothing runs: other tasks are refused with `ConcurrentSessionError`, and a generator left unfinished
at the end of the block keeps the session busy after the transaction ends.

Hold the session only while the method uses it, and yield outside it:

```python
from collections.abc import AsyncIterator


class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def stream_all(self, batch_size: int = 100) -> AsyncIterator[BookModel]:
        async with self._get_session() as session:
            result = await session.stream_scalars(self._find_query())
        while True:
            async with self._get_session():
                books = await result.fetchmany(batch_size)
            if not books:
                return
            for book in books:
                yield book  # the session is not in use here
```

Iterate inside the transaction:

```python
async with uow.transaction(read_only=True) as active_uow:
    async for book in active_uow.books.stream_all():
        ...
```

The synchronous version uses `session.scalars()`, with `.execution_options(yield_per=batch_size)` on the query so
that the rows are not all loaded at once. When the result is small, return a list instead.

## Depend on an interface

`SQLAlchemyRepositoryInterface` and `SQLAlchemyAsyncRepositoryInterface` are protocols with the methods of the
repositories. Extend them with your custom methods, so that the domain doesn't depend on the implementation:

```python
from typing import Protocol

from sqlalchemy_bind_manager.repository import SQLAlchemyAsyncRepositoryInterface


class BookRepositoryInterface(SQLAlchemyAsyncRepositoryInterface[BookModel], Protocol):
    async def find_available(self) -> list[BookModel]: ...
```

See [Depend on the repositories you use](dependency_injection.md).
