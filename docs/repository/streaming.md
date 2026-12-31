# Read large results

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](../migration-v1.md).
///

`find()` loads all its results in memory. When there can be too many, `stream_find()` runs one query and gives you the
models in lists, one batch at a time.

## Choose how to read

| You want to | Use |
|---|---|
| read a result that fits in memory | `find()` |
| read a large result once, from start to end, with quick work on each batch | `stream_find()` |
| show one page to a user | `paginated_find()` or `cursor_paginated_find()` |
| do slow work on each batch, such as calling another service | `cursor_paginated_find()`, with [a transaction for each page](#a-transaction-for-each-page) |
| commit each batch on its own, or resume after a failure | `cursor_paginated_find()`, with [a transaction for each page](#a-transaction-for-each-page) |
| read a very large table on MySQL or MariaDB | `cursor_paginated_find()`, see [MySQL and MariaDB](#mysql-and-mariadb) |

A stream and a paginated loop use about the same memory. A stream runs a single query, while pagination runs two for
each page, the page and the count of the results. In exchange, a stream keeps one transaction and one database
connection from the first batch to the last.

## Stream models

Iterate inside a transaction, a read-only one if you don't change anything:

```python
async with uow.transaction(read_only=True) as active_uow:
    async for books in active_uow.books.stream_find(
        search_params={"author_id": 1}, order_by=["id"], batch_size=1000
    ):
        await search_index.add_many(books)
```

- `search_params` and `order_by` are the same as in `find()`.
- `batch_size` is the number of models in each list, 100 by default. The last list can be shorter, and no list is
  empty: without results, the loop never runs.
- The [maximum query limit](usage.md#maximum-query-limit) of the paginated methods doesn't apply.
- Mistakes in the arguments, such as an unknown column or a `batch_size` lower than 1, raise when the loop starts, not
  when `stream_find()` is called.

To work on one model at a time, add a loop:

```python
async with uow.transaction(read_only=True) as active_uow:
    async for books in active_uow.books.stream_find():
        for book in books:
            print(book.title)
```

Don't collect the models in a list of your own: they would all stay in memory, as with `find()`.

Synchronous repositories work the same way, with `for` instead of `async for`. To stream a query that `stream_find()`
can't express, write a [custom method](custom.md#methods-that-yield-results).

## Change the models you stream

Use a read-write transaction, and save each list before moving to the next one:

```python
async with uow.transaction() as active_uow:
    async for books in active_uow.books.stream_find(order_by=["id"], batch_size=1000):
        for book in books:
            book.title = book.title.strip()
        await active_uow.books.save_many(books)
```

Without `save_many()` the changes are stored too, by the commit, but every changed model stays in memory until then.

All the batches commit together when the block ends, and an error rolls all of them back. To undo only the batch that
fails, run its work in a [savepoint](uow.md#savepoints), and catch the error outside the savepoint.

### A transaction for each page

To commit each batch on its own, or when the work on a batch is slow, use `cursor_paginated_find()` and open a
transaction for each page:

```python
from sqlalchemy_bind_manager.repository import CursorReference

cursor: CursorReference[int] | None = None  # the type of the column
while True:
    async with uow.transaction() as active_uow:
        page = await active_uow.books.cursor_paginated_find(50, cursor_reference=cursor)
        for book in page.items:
            book.title = book.title.strip()
    cursor = page.page_info.end_cursor  # store it, to resume from here after a failure
    if not page.page_info.has_next_page:
        break
```

When the work on each page is slow, read the page in a read-only transaction, do the work after the block, and save the
results in a second transaction, as in [Keep transactions short](uow.md#keep-transactions-short).

The cursor must be on a unique column, like the primary key used here: with repeated values, some models are skipped.
Pages have at most 50 models, unless you change the [maximum query limit](usage.md#maximum-query-limit).

## While a stream is open

**The connection is taken until the stream ends.** Long streams keep a connection of the pool, and a transaction open in
the database. Keep the work between two lists short.

**Other operations can run between two lists.** The transaction is marked as in use only while a batch is fetched, so
the loop can call other repository methods, and so can other tasks using the same `active_uow`. This also means that
another task can change data between two lists. Whether the open stream returns the models saved meanwhile depends on
the database. Give work that must be isolated its own transaction.

**A timeout while a batch is fetched ends the transaction.** This is true for every query: for example, if
`asyncio.wait_for(anext(stream), 5)` expires, the transaction can't be used any more.

**The stream belongs to its transaction.** Asking for another batch after the block raises `NoActiveTransactionError`.

## Relationships

Name the relationships you need, as in the other methods: `stream_find(load=["author", "tags"])`. Single models are
joined to the query, and collections take one more query for each batch. See [Relationships](relationships.md).

- A collection mapped as `lazy="joined"` can't be streamed, and raises `InvalidRequestError`. The database returns one
  row for each item of the collection, so a batch could end in the middle of one. Map it as `lazy="selectin"`, or
  leave the default and name it in `load`. The same applies to a collection whose
  [`"bind_manager.load_strategy"`](relationships.md#choose-how-load-loads-a-relationship) is `"joined"`: use
  `"selectin"`. A joined relationship to a single model, such as the author of a book, works.
- Relationships that are not loaded behave as [everywhere else](relationships.md#lazy-loading). In a synchronous block,
  reading one in the loop runs a query for each model: with many models, name it in `load` instead.

## MySQL and MariaDB

All the rows are read into memory when the stream starts, and only the models are created one batch at a time. You save
the memory of the models, not that of the rows.

The drivers of these databases can't keep a result open while the connection runs another query: they drop the rows not
read yet, with no error. The library reads the rows at once so that no model is lost. If the rows don't fit in memory,
use [a transaction for each page](#a-transaction-for-each-page).

## Repositories built with a bind

Prefer a unit of work to stream. With a [repository built with a bind](usage.md#repositories-built-with-a-bind), the
stream runs in a transaction of its own, which lasts until the loop ends, and every other call in the loop uses a
second connection. This has some consequences:

- **Close the stream if you can leave the loop early**, with `break`, `return` or an error. Use `aclosing()`, or
  `closing()` for a synchronous repository. Otherwise the connection stays in use until Python discards the stream:

    ```python
    from contextlib import aclosing

    async with aclosing(books.stream_find()) as stream:
        async for batch in stream:
            if not await process(batch):
                break
    ```

- **You can't save or delete the models you stream.** They belong to the transaction of the stream until it ends, so
  `save()` and `delete()` raise `InvalidRequestError`.
- **Changes to those models are stored anyway**, when the loop ends, because the transaction of the stream commits.
  If the loop is left early, they are lost.
- **On SQLite, writing in the loop can fail** with `database is locked`, because the stream is still reading from
  another connection.

In a unit of work none of this applies: the stream and the other calls share one transaction, and leaving the loop early
needs nothing special.
