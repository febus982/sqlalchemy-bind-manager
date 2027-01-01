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
| `stream_find(search_params, order_by, *, batch_size)` | yield the same models as `find()` in lists, without loading them all at once |
| `paginated_find(search_params, order_by, items_per_page, page)` | return one page of results, with the page information |
| `cursor_paginated_find(search_params, order_by, items_per_page, cursor, *, find_before_cursor, count_total)` | return the results after or before a cursor, with the cursors of the page, see [Cursor pages](#cursor-pages) |

In a unit of work, repositories never begin, commit, roll back or close a transaction. The writes flush at once, so primary keys and
column defaults are populated, and constraint errors are raised by the call. The reads write the
pending changes of the transaction before they query, which is SQLAlchemy's autoflush, and `get()` is no exception.

`get()` takes the value of the primary key. If the key is composite, it takes a tuple of values in the order of the key, or
a dictionary by attribute name. `get_many()` takes a list of them:

```python
async with uow.transaction(read_only=True) as active_uow:
    line = await active_uow.order_lines.get((1, 2))
    lines = await active_uow.order_lines.get_many([(1, 2), {"order_id": 3, "line": 1}])
```

A model mapped to a view, a query or an outer join can have rows with a `NULL` in a composite key: use `None` for that
value, as in `(2, None)`. Cursor pages include these rows too.

An identifier that doesn't match the key raises SQLAlchemy's `InvalidRequestError`. With a composite key, `get_many()`
needs a database that compares several columns at once, as SQLite, PostgreSQL, MySQL and MariaDB do, and SQL Server
doesn't.

The other methods support composite keys too.

Filters are a dictionary of column names and values, and the order is a list of column names, each one optionally in a
tuple with `"asc"` or `"desc"`:

```python
async with uow.transaction(read_only=True) as active_uow:
    books = await active_uow.books.find(
        search_params={"author_id": 1},
        order_by=[("published", "desc"), "title"],
    )
```

Define in the model how to load the relationships you always need, with `lazy="joined"` or `lazy="selectin"`. For the
others, the methods that return models from a query accept `load=`, the names of the relationships to load with them:

```python
async with uow.transaction(read_only=True) as active_uow:
    book = await active_uow.books.get(1, load=["author"])
```

The parameters after `*` in the table, and `load`, are keyword-only.

Relationships that are not loaded can't be read after the transaction. In asynchronous code, reading them inside it
needs an `await`. See [Relationships](relationships.md).

`find()` loads all its results in memory. To read more than fits, use `stream_find()`, see
[Read large results](streaming.md).

### Cursor pages

`cursor_paginated_find()` returns the page after a row, instead of a page number. The rows added or deleted in the
meantime don't move the pages, and the last page is as fast as the first. The position of the row is a string, the cursor:

```python
async with uow.transaction(read_only=True) as active_uow:
    page = await active_uow.books.cursor_paginated_find(order_by=["title"])

    # The next page
    end = page.page_info.end_cursor
    page = await active_uow.books.cursor_paginated_find(order_by=["title"], cursor=end)

    # Back to the first one
    start = page.page_info.start_cursor
    page = await active_uow.books.cursor_paginated_find(
        order_by=["title"], cursor=start, find_before_cursor=True
    )
```

`page_info.total_items` is `None`, because counting the models of all the pages is another query, much slower than the page
in a large table. Ask for it if you need it, for example only on the first page:

```python
page = await active_uow.books.cursor_paginated_find(count_total=True)
```

The items are always in the order you ask for, also with `find_before_cursor=True`. `has_next_page` and
`has_previous_page` tell when to stop. No row is skipped if the values of a column repeat, because the primary key is
always added to the order, in the direction of the last column.

A cursor belongs to its query. Repeat the same `search_params` and `order_by` in each call: the page size, the direction,
`load` and `count_total` can change. Otherwise the call raises `InvalidCursorError` before any query runs, as it does for a malformed
cursor. A changed filter is noticed if its value is a `None`, `bool`, `int`, `float`, `str`, `UUID`, `date`, `datetime`, `time`,
`Decimal` or enum. For other types, only a changed name is. If the cursors come from the clients of an API, answer with a client error, such as HTTP 400.

**Cursors are not secret.** Anyone can decode the values of the row they contain, and change them. A changed value can also
be refused by the database, such as a number too large for the column, which raises an error of SQLAlchemy or of the driver:
signed cursors prevent it. To sign or encrypt
them, to change the filters between pages, or to order by a type they don't support, such as `float`, see
[Change how cursors are encoded](custom.md#change-how-cursors-are-encoded).

**On MySQL and MariaDB, native `ENUM` columns are sorted by position**, the order of the values in the definition of the
column. Pages follow it, but get slower the further they are, because the database reads the index from its start.
If the values of the column are reordered, or one is added before others, the cursors issued before mark another position.
`Enum(..., native_enum=False)` in the model avoids both, and sorts by text. `SET` columns are refused with
`InvalidConfigError`.

**Order cursor pages by columns that can't be `NULL`.** Nullable columns work, and no rows are skipped, but:

* **The position of the `NULL` rows depends on the database.** In ascending order, they come first on SQLite, MySQL and
  MariaDB, and last on PostgreSQL. In descending order, it's the opposite. `find()` orders them the same way.
* **Some pages are slower.** When the `NULL` rows are still to come, in either direction, the database can't go straight
  to the cursor's position in the index. On a database the library doesn't know, it sorts the rows on every page.

For any column, create an index on the `order_by` columns followed by the primary key, such as `(created_at, id)`. Without
it, the database sorts the rows on every page. Columns in different directions, such as
`[("created_at", "desc"), "title"]`, need an index with the same directions, and on MySQL they are slower even with it.

### Maximum query limit

Paginated queries return at most 50 items per page, to avoid loading large pages by mistake. A larger `items_per_page` is
reduced to the limit, and `page_info.items_per_page` is the size used. Override `_max_query_limit` in a
[custom repository](custom.md) to change it:

```python
class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel
    _max_query_limit = 2000
```

`items_per_page` is still 50 by default: pass it to read larger pages.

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

`stream_find()` is the exception: its transaction lasts until the loop ends, and its models belong to it. Read
[Streams with a bind](streaming.md#repositories-built-with-a-bind) before using it.

Prefer a unit of work, even for code that uses only one repository: adding a second repository, a read-only block or
a transaction that spans two calls doesn't change how the code receives it.

Calling a repository built with a bind inside a unit of work block opens a second, independent transaction. Inside a
block, use the repositories of `active_uow`.

Models returned by the other methods of a repository built with a bind are detached: their loaded attributes stay
readable, but relationships that were not loaded raise when read. [Name them in `load=`](relationships.md).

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
