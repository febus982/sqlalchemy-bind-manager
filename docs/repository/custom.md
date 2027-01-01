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
        return await self.get(book_id, load=["author"])

    async def find_with_available_copies(self) -> list[BookModel]:
        copies = selectinload(BookModel.copies.and_(CopyModel.available))
        stmt = self._find_query({"available": True}).options(copies)
        async with self._use_session() as session:
            return list((await session.execute(stmt)).scalars().unique())


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)
```

`active_uow.books` is typed as `BookRepository`, so the custom methods type check:

```python
async with uow.transaction(read_only=True) as active_uow:
    available = await active_uow.books.find_available()
```

`load=` loads whole [relationships](relationships.md). For anything else, such as a part of a collection, add
SQLAlchemy's loader options to the query, as `find_with_available_copies()` does. They also work on the queries
returned by `self._paginate_query_by_page()` and `self._cursor_paginated_query()`. Call `unique()` on the result:
SQLAlchemy requires it when a query joins a collection.

## What a method can use

These members are the supported API for subclasses. Everything else is internal, and may change without notice.

| Member | Purpose |
|---|---|
| `self._use_session()` | a context manager that lends the session of the transaction for one operation |
| `self._model` | the mapped class, which the subclass must set |
| `self._max_query_limit` | the maximum page size of paginated queries, 50 by default, which you can override |
| `self._find_query(search_params, order_by)` | build a filtered and ordered `Select` |
| `self._paginate_query_by_page(stmt, items_per_page, page)` | add offset pagination to a query |
| `self._cursor_paginated_query(stmt, search_params, order_by, items_per_page, cursor, *, find_before_cursor)` | add [cursor pagination](#add-cursor-pages-to-a-query) to a query |
| `self._build_cursor_page(rows, total_items, search_params, order_by, items_per_page, cursor, *, find_before_cursor)` | make the page, with its cursors, from the rows of that query |
| `self._cursor_codec` | the class that [encodes the cursors](#change-how-cursors-are-encoded), which you can override |
| `self._count_query(stmt)` | wrap a query in a count |
| `self._model_pk()` | the name of the primary key attribute of the model, or `NotImplementedError` if the key is composite |
| `self._fail_if_invalid_models(instances)` | refuse models of another class |

A method that writes calls `session.flush()` inside its block, as `save()` does, so that errors are raised by the
call:

```python
class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel

    async def archive(self, order: OrderModel) -> None:
        self._fail_if_invalid_models([order])
        order.status = "archived"
        async with self._use_session() as session:
            await session.flush()
```

Never begin, commit, roll back or close the session: the unit of work does it. In a read-only transaction, the flush
raises `ReadOnlyTransactionError`.

## Change how cursors are encoded

A codec is a class that translates the position of a row to a cursor, and back. Set it as `_cursor_codec`. The library has
two:

| | `StrictCursorCodec`, the default | `LooseCursorCodec` |
|---|---|---|
| The cursor contains | the values of the row, and a hash of the query | only the values |
| Another model, `search_params` or `order_by` | raises `InvalidCursorError` | is not noticed |
| Values of the wrong number or type | raise `InvalidCursorError` | raise `InvalidCursorError` |
| Use it | unless you have a reason not to | to change the filters between pages |

```python
class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel
    _cursor_codec = LooseCursorCodec
```

With `LooseCursorCodec`, **a cursor used with another order returns wrong pages with no error**, if the columns have the
same types: for example, when a client changes the sorting of a table and sends the old cursor. It also accepts the
cursors of `StrictCursorCodec`, so you can change to it without refusing those that clients hold. The opposite is not true:
`StrictCursorCodec` refuses the cursors of `LooseCursorCodec`, because they have no hash.

To sign the cursors, so that clients can't change them, write your own codec:

```python
class SignedCursorCodec:
    key = settings.cursor_key  # bytes

    @classmethod
    def _sign(cls, cursor: str) -> str:
        return hmac.new(cls.key, cursor.encode(), hashlib.sha256).hexdigest()

    @classmethod
    def encode(cls, position: CursorPosition) -> str:
        cursor = StrictCursorCodec.encode(position)
        return f"{cursor}.{cls._sign(cursor)}"

    @classmethod
    def decode(cls, cursor: str) -> CursorPosition:
        content, _, signature = cursor.partition(".")
        if not hmac.compare_digest(signature.encode(), cls._sign(content).encode()):
            raise InvalidCursorError("The signature of the cursor is wrong.")
        return StrictCursorCodec.decode(content)


class SignedOrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel
    _cursor_codec = SignedCursorCodec
```

A codec has two static or class methods, and is never instantiated:

* `encode(position)` returns the cursor of a `CursorPosition`, which has the `values` of the row and the `query` hash.
* `decode(cursor)` returns the position, or raises `InvalidCursorError` if the cursor is malformed. If its `query` is
  `None`, the repository doesn't check the query.

A codec that doesn't use the hash can set `uses_query_hash = False`, as `LooseCursorCodec` does. The repository then never
computes it, and `position.query` is `None`. A class that extends `LooseCursorCodec` inherits it.

They must not do I/O. The repository always checks the number and the types of the values, and never takes column names or
filters from a cursor.

The codecs of the library support `None`, `bool`, `int`, `str`, `UUID`, `date`, `datetime`, `time` and `Decimal`. Ordering by a column
of another type raises `InvalidConfigError`.

Every codec supports `Enum` columns: the repository passes the text that the database stores to `encode()`, which is the name
of the member unless the column has `values_callable`, and expects it from `decode()`. For native `ENUM` columns on MySQL and MariaDB, it
passes and expects the position of the value, an `int`.

## Add cursor pages to a query

`self._cursor_paginated_query()` adds a cursor page to a query, and `self._build_cursor_page()` makes the result from its
rows, with the cursors of the page:

```python
class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def find_by_author(
        self, author_id: int, cursor: str | None = None
    ) -> "CursorPaginatedResult[BookModel]":
        stmt = self._find_query().where(BookModel.author_id == author_id)
        # Repeated below: a cursor belongs to these filters and this order
        search_params, order_by = {"author_id": author_id}, ["title"]
        page_stmt = self._cursor_paginated_query(
            stmt, search_params, order_by, cursor=cursor
        )
        async with self._use_session() as session:
            total = (await session.execute(self._count_query(stmt))).scalar_one()
            rows = (await session.execute(page_stmt)).unique().all()
        return self._build_cursor_page(
            rows, total, search_params, order_by, cursor=cursor
        )
```

* Keep the quotes of `"CursorPaginatedResult[BookModel]"`: it is a pydantic class, which raises an error for a model
  outside of an annotation in quotes.
* The query must have no order and no limit, and return each model only once: add `distinct()` if a join repeats them.
* Pass the same `search_params`, `order_by`, `items_per_page`, `cursor` and `find_before_cursor` to both methods. Without
  `items_per_page`, the page has `_max_query_limit` models.
* The methods can't see the filters of the query. Describe them in `search_params`, or a cursor made with other filters is
  not refused. It can have any names and values, and doesn't filter the query.
* If you don't need the total, skip the count and pass `None` instead, as `cursor_paginated_find()` does by default.

The first column of the query is the model. It can return two models more than the page, which tell if there are other
pages, so don't use its rows as the page.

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

Don't keep a value in `self`, such as a cache. With a bind, each call runs on a copy of the repository, so the attributes it sets are lost. In a
unit of work, the repository lasts for one transaction.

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

To read a large result in batches, pass a query to `self._stream()` and yield the lists it returns:

```python
from collections.abc import AsyncGenerator


class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def stream_available(self) -> AsyncGenerator[list[BookModel], None]:
        stmt = self._find_query({"available": True})
        async for books in self._stream(stmt, batch_size=500):
            yield books
```

Iterate inside the transaction:

```python
async with uow.transaction(read_only=True) as active_uow:
    async for books in active_uow.books.stream_available():
        ...
```

The query selects a single model or column. To load collections, use `selectinload()`: `joinedload()` can't be
streamed. In a synchronous repository, the method is a plain generator: `yield from self._stream(stmt)`.

Call `self._stream()` from a public method: with a bind, the transaction of that method keeps the result open. For
filters on columns, `stream_find()` is enough. [Read large results](streaming.md) explains when to stream, and what to
know while a stream is open: it applies to custom methods too.

Never `yield` inside `self._use_session()`. A generator pauses at each `yield`, and the transaction stays marked
as in use while nothing runs: other tasks are refused with `ConcurrentSessionError`, and a generator left unfinished
at the end of the block keeps the session busy after the transaction ends. `self._stream()` holds the session only while
it fetches a batch.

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
