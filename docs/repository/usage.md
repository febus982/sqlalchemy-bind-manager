# Repository usage

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](../migration-v1.md).
///

A repository reads and writes the models of one class. `SQLAlchemyRepository` and `SQLAlchemyAsyncRepository` work
the same way, with and without `await`.

Use repositories through a [unit of work](uow.md), which decides where each transaction starts and ends:

```python
class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)


uow = AppUnitOfWork([sa_manager.get_async_bind()])

async with uow.transaction() as active_uow:
    book = await active_uow.books.get(1)
```

## Methods

| Method | Does |
|---|---|
| `get(identifier)` | return the model with this primary key, or raise `ModelNotFoundError` |
| `get_many(identifiers)` | return the models with these primary keys, skipping the ones that don't exist, in no guaranteed order |
| `save(instance)` | store a model, and return it |
| `save_many(instances)` | store several models, and return them in a list |
| `delete(instance)` | delete a model |
| `delete_many(instances)` | delete several models |
| `find(search_params, order_by)` | return the models matching the filters, in the given order |
| `stream_find(search_params, order_by, batch_size)` | yield the same models as `find()` in lists, without loading them all at once |
| `paginated_find(items_per_page, page, search_params, order_by)` | return one page of results, with the page information |
| `cursor_paginated_find(items_per_page, cursor_reference, is_before_cursor, search_params)` | return the results before or after a `CursorReference`, with the cursor information |

In a unit of work, repositories never begin, commit, roll back or close a transaction. The writes flush at once, so primary keys and
column defaults are populated, and constraint errors are raised by the call. The reads don't write anything, beyond
SQLAlchemy's autoflush.

Filters are a dictionary of column names and values, and the order is a list of column names, each one optionally in a
tuple with `"asc"` or `"desc"`:

```python
async with uow.transaction(read_only=True) as active_uow:
    books = await active_uow.books.find(
        search_params={"author_id": 1},
        order_by=[("published", "desc"), "title"],
    )
```

### Read large results in batches

`find()` loads all its results in memory. For large ones, `stream_find()` runs one query and yields lists of
`batch_size` models, 100 by default:

```python
async with uow.transaction(read_only=True) as active_uow:
    async for books in active_uow.books.stream_find(
        search_params={"author_id": 1}, order_by=["id"], batch_size=1000
    ):
        await search_index.add_many(books)
```

Every list has `batch_size` models, except the last one, which can be shorter. Without results, the loop never runs.
Other repository methods can run between two lists. Whether an open stream also returns the models saved meanwhile
depends on the database.

A stream holds its transaction, and a database connection, until it ends. When each batch is slow to process, must be
committed on its own, or the work must resume after a failure, use `cursor_paginated_find()` on a unique column
instead, with a transaction for each page.

/// note | Limits

- Models with a collection mapped as `lazy="joined"` can't be streamed: a batch could end in the middle of a
  collection, so SQLAlchemy raises `InvalidRequestError`. Map it as `lazy="selectin"`, or use `selectinload()` in a
  [custom method](custom.md#methods-that-yield-results).
- On MySQL and MariaDB, all the rows are read into memory at once, and only the models are created one batch at a
  time: their drivers can't keep a result open while other queries run. For very large tables, use
  `cursor_paginated_find()`.
///

### Maximum query limit

Paginated queries return at most 50 items per page, to avoid loading large pages by mistake. Override
`_max_query_limit` in a [custom repository](custom.md) to change it:

```python
class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel
    _max_query_limit = 2000
```

The limit does not apply to `find()` and `stream_find()`, which are not paginated.

## Repositories built with a bind

A repository can also be built with a bind, without a unit of work. Each call of a public method is then a complete
transaction, committed before it returns:

```python
books = SQLAlchemyAsyncRepository(model_class=BookModel, bind=sa_manager.get_async_bind())

book = await books.get(1)  # a transaction, committed
book.title = "New title"
await books.save(book)  # another transaction, committed
```

This is a shortcut, for scripts or code where each call stands alone. Compared with a unit of work:

| | Unit of work | Repository built with a bind |
|---|---|---|
| A transaction is | the `transaction()` block | each call |
| Several calls, or several repositories, commit together | yes | no: if the second call fails, the first stays committed |
| Read-only transactions | `transaction(read_only=True)` | no: reads commit too |
| After-commit hooks, savepoints, `use_session()` | yes | no |
| Tests without a database | [`FakeUnitOfWork`](../testing.md) | a mock of the repository |

`stream_find()` keeps its transaction and its connection until the loop ends. To leave the loop early, close the
stream with `aclosing()`, or `closing()` for a synchronous repository, so that the connection is released at once:

```python
from contextlib import aclosing

async with aclosing(books.stream_find()) as stream:
    async for batch in stream:
        if not await process(batch):
            break
```

While the stream is open, its models belong to its transaction: the changes made to them are stored when it ends,
and `save()` and `delete()` refuse them. To change the models you stream, use a unit of work.

Prefer a unit of work, even for code that uses only one repository: adding a second repository, a read-only block or
a transaction that spans two calls doesn't change how the code receives it.

Calling a repository built with a bind inside a unit of work block opens a second, independent transaction. Inside a
block, use the repositories of `active_uow`.

Models returned by the other methods of a repository built with a bind are detached: their loaded attributes stay
readable, but relationships that were not loaded raise when read.

## Typing and interfaces

The repositories are fully typed. `SQLAlchemyRepositoryInterface` and `SQLAlchemyAsyncRepositoryInterface` are
protocols with their methods, for code that should not depend on the implementation:

```python
from sqlalchemy_bind_manager.repository import SQLAlchemyAsyncRepositoryInterface


async def publish(books: SQLAlchemyAsyncRepositoryInterface[BookModel], book_id: int) -> None:
    book = await books.get(book_id)
    book.published = True
    await books.save(book)
```

To pass only the repositories a function uses, typed with a protocol, see
[Depend on the repositories you use](dependency_injection.md).
