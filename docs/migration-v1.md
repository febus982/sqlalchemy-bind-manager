# Migrating from v0 to v1

/// admonition | Version 1 is in development
    type: warning

This page lists every change needed to upgrade from v0. It is reviewed again before v1 is released.
///

## Update SQLAlchemy

v1 requires SQLAlchemy 2.0.38 or later, and also accepts 2.1. v0 accepted any 2.0 version, and no later
one.

## Install mypy yourself

v0 installed mypy with SQLAlchemy, and v1 doesn't. If your project uses mypy, add it to your own
development dependencies.

## Replace `get_bind()` with the typed accessors

| v0 | v1 |
|---|---|
| `sa_manager.get_bind()` for a synchronous engine | `sa_manager.get_sync_bind()` |
| `sa_manager.get_bind()` for an asynchronous engine | `sa_manager.get_async_bind()` |
| `sa_manager.get_bind(name)` for either kind | `sa_manager.get_binds()[name]` |

`get_bind()` has been removed, and calling it raises an `AttributeError`. It could return a
`SQLAlchemyBind` or a `SQLAlchemyAsyncBind`, so type checkers rejected its result where one specific
kind was required. The typed accessors return the precise type.

Most applications use only one kind of engine, so this is usually a search and replace:

```python
# v0
bind = sa_manager.get_bind()
analytics_bind = sa_manager.get_bind("analytics")

# v1, synchronous engines
bind = sa_manager.get_sync_bind()
analytics_bind = sa_manager.get_sync_bind("analytics")

# v1, asynchronous engines (`async_engine=True`)
bind = sa_manager.get_async_bind()
analytics_bind = sa_manager.get_async_bind("analytics")
```

Using the accessor of the wrong kind raises `UnsupportedBindError`.

### Code that handles both kinds of bind

Use `get_binds()`, which returns all the binds by name:

```python
# v0
engine = sa_manager.get_bind(name).engine

# v1
engine = sa_manager.get_binds()[name].engine
```

An unknown name raises a `KeyError` here, instead of `NotInitializedBindError`. If this code is in an
Alembic `env.py` copied from our example, replace the file instead, see [Alembic](#alembic).

## Declare models without the bind manager

| v0 | v1 |
|---|---|
| `bind.declarative_base` | your own `DeclarativeBase` class |
| `bind.registry_mapper`, `sa_manager.get_mapper()` | your own `registry()` |
| `bind.registry_mapper.metadata` | `Base.metadata`, or `bind.metadata` if you provide it to the manager |

The manager no longer creates a mapping registry, and the attributes and method on the left have been
removed. SQLAlchemy maps a class once per process, so a second manager in the same process could not map
the models again, and had no tables to give to Alembic.

### Declarative models

Create a base class, and pass its metadata to the manager:

```python
# v0
sa_manager = SQLAlchemyBindManager(config)

class MyModel(sa_manager.get_bind().declarative_base):
    ...

# v1
class Base(DeclarativeBase):
    pass

class MyModel(Base):
    ...

sa_manager = SQLAlchemyBindManager(config, metadata=Base.metadata)
```

### Imperative models

Create a registry, and map the models at module level instead of in a function that receives the manager:

```python
# v0
def init_tables(sa_manager):
    mapper = sa_manager.get_mapper()
    books = Table("books", mapper.metadata, Column("id", Integer, primary_key=True))
    mapper.map_imperatively(BookModel, books)

sa_manager = SQLAlchemyBindManager(config)
init_tables(sa_manager)

# v1
mapper_registry = registry()

books = Table("books", mapper_registry.metadata, Column("id", Integer, primary_key=True))
mapper_registry.map_imperatively(BookModel, books)

sa_manager = SQLAlchemyBindManager(config, metadata=mapper_registry.metadata)
```

The module containing the mapping must be imported before the models are used in a query.

### Multiple databases

Create one base class or registry for each bind that had its own models, and pass the metadata by bind name:

```python
sa_manager = SQLAlchemyBindManager(
    config={"default": default_config, "analytics": analytics_config},
    metadata={"default": Base.metadata, "analytics": AnalyticsBase.metadata},
)
```

### Alembic

`get_bind_mappers_metadata()` now returns the metadata you provide, and raises `InvalidConfigError` if a
bind has none. If a bind has no models, provide an empty `MetaData()`.

If your `env.py` is a copy of our v0 example, replace it with the one in
[Alembic integration](manager/alembic.md), which calls `run_migrations()` from
`sqlalchemy_bind_manager.alembic`. The migration logic now comes with the package, and fixes problems
of the example: it failed on Python 3.14 and with synchronous engines, and logged a `MissingGreenlet`
error at exit with asynchronous engines.

1. Install the package with its `alembic` extra: `sqlalchemy-bind-manager[alembic]`.
2. Keep in `env.py` what is specific to your application: logging, the import of your manager and of
   your models. Replace the rest with `run_migrations(sa_manager)`. If you set `USE_TWOPHASE = True`,
   use `run_migrations(sa_manager, use_twophase=True)`.
3. Replace `script.py.mako` with the new one. Existing revision files keep working, because the
   functions they contain have the same names.
4. Add `revision_environment = true` to the Alembic configuration, so the new `script.py.mako` gets the
   bind names also for `alembic revision` without `--autogenerate`.
5. Rename binds whose name is not valid in a Python function name, such as `read-replica`: the
   revision files could not be generated for them anyway.

If your `env.py` declares its own models on `bind.declarative_base`, use a base class with the same
metadata instead:

```python
class Base(DeclarativeBase):
    metadata = sa_manager.get_bind_mappers_metadata()[name]
```

### Dependency injection containers

`dependency-injector` copies plain values used as provider arguments. The manager would receive a copy of
the metadata, without the tables added later. Wrap it in an `Object` provider:

```python
class Container(DeclarativeContainer):
    bind_manager = Singleton(
        SQLAlchemyBindManager,
        config=...,
        metadata=Object({"default": Base.metadata}),
    )
```

### Tests

Remove the calls to `clear_mappers()` if your models are mapped at module level. Their module is not
executed again, so the models would stay unmapped for the following tests. Each test can create its own
manager and use the same models.

Tests that don't need a database can use an empty configuration. Mapping the models and creating a
manager don't connect to a database.

Code that receives a unit of work can be tested without a database, and without patching, with
`FakeUnitOfWork` from `sqlalchemy_bind_manager.testing`, and code that receives
a repository with a mock built by `create_autospec`. See
[Testing](testing.md).

## Replace `dispose_engines()` with a context manager

| Engines | v0 | v1 |
|---|---|---|
| Only synchronous | `sa_manager.dispose_engines()` | `with sa_manager:` |
| Asynchronous, or both kinds | `sa_manager.dispose_engines()` | `async with sa_manager:` |

`dispose_engines()` has been removed, and calling it raises an `AttributeError`. It could not close the
connections of asynchronous engines, because closing them must be awaited.

The manager disposes its engines when the block exits:

```python
# v0
sa_manager = SQLAlchemyBindManager(config)
...
sa_manager.dispose_engines()

# v1, only synchronous engines
with SQLAlchemyBindManager(config) as sa_manager:
    ...

# v1, asynchronous engines, or both kinds
async with SQLAlchemyBindManager(config) as sa_manager:
    ...
```

Using `with` when there are asynchronous engines raises `UnsupportedBindError`.

If your application never called `dispose_engines()`, no change is required, but we recommend to enter the
manager if you have asynchronous engines. See [how to use it, with a FastAPI example](manager/config.md#bind-engines-lifecycle).

## Run repositories in a transaction

| v0 | v1 |
|---|---|
| `Repository(bind)`, committing on each call | a repository declared on a unit of work, used in `with uow.transaction() as active_uow:` and committed once at the end, or `Repository(bind=...)`, still committing on each call |
| `Repository(session=...)` | a repository declared on the unit of work, used as `active_uow.books` |
| `from sqlalchemy_bind_manager.repository import UnitOfWork` | `from sqlalchemy_bind_manager.uow import UnitOfWork` |
| `UnitOfWork(bind)` | `UnitOfWork([bind])` |
| `with uow.transaction() as session:` | `as active_uow`, with the session from `with active_uow.use_session() as session:` |
| `register_repository()`, `uow.repository(name)` | `books = repository(BookModel)` on the class, used as `active_uow.books` |
| `RepositoryNotFoundError` | removed |
| `with self._get_session(commit=False) as session:` in subclasses | `with self._use_session() as session:`: renamed, no `commit` parameter |

Repositories run in a transaction of a unit of work, which commits when its block ends without errors, and
rolls back otherwise. A repository built with a bind still runs each call in its own transaction, as in v0.

/// tip | Move to a unit of work

`Repository(bind=...)` is the shortest upgrade, but we recommend moving to a unit of work, even for code that uses
a single repository: it types the repositories, lets the code decide where each transaction starts and ends, adds
read-only transactions and after-commit hooks, and can be replaced by `FakeUnitOfWork` in tests.
`AsyncUnitOfWork` supports both synchronous and asynchronous after-commit hooks. See
[Units of work](#units-of-work).
///

### Imports

`UnitOfWork` and `AsyncUnitOfWork` moved to `sqlalchemy_bind_manager.uow`, with the functions that declare
repositories. `sqlalchemy_bind_manager.repository` exports only the repositories and their result types:

```python
# v0
from sqlalchemy_bind_manager.repository import SQLAlchemyRepository, UnitOfWork

# v1
from sqlalchemy_bind_manager.repository import SQLAlchemyRepository
from sqlalchemy_bind_manager.uow import UnitOfWork, repository
```

Importing `UnitOfWork` or `AsyncUnitOfWork` from `sqlalchemy_bind_manager.repository` raises an `ImportError`.

### Repositories created with a bind

Pass the bind with the `bind=` keyword. Each call still runs in its own transaction, committed before it
returns:

```python
# v0
repo = BookRepository(bind=sa_manager.get_bind())
repo.save(book)        # commits

# v1, synchronous engines
repo = BookRepository(bind=sa_manager.get_sync_bind())
repo.save(book)        # commits

# v1, asynchronous engines
repo = BookRepository(bind=sa_manager.get_async_bind())
await repo.save(book)  # commits
```

/// tip | Consider a unit of work, even for one repository

A repository built with a bind is the shortest upgrade, but a [unit of work](#units-of-work) gives the code
more control, at the cost of a class declaration:

* `transaction(read_only=True)` rolls back at the end and refuses writes. With a bind, reads commit.
* The code decides where a transaction ends: several calls can commit or fail together. With a bind, each call
  is a transaction of its own.
* Code that receives the unit of work can be tested with `FakeUnitOfWork`, see [Testing](testing.md).
///

The transactions behave as in v0, except that reads commit too:

| | v0 | v1 |
|---|---|---|
| A write (`save`, `save_many`, `delete`, `delete_many`) | its own transaction, committed before the call returns, rolled back if it fails | the same |
| A read (`get`, `get_many`, `find`, `paginated_find`, `cursor_paginated_find`) | its own transaction, never committed | its own transaction, committed: with no writes, the database is left the same |
| A custom method | each operation inside it, its own transaction | one transaction for the whole method |
| Returned models | detached, with their loaded attributes readable | the same |
| Two calls | two transactions | the same |

What you change, or may notice:

* Every constructor parameter is keyword-only: `bind=`, and `model_class=` for the generic repository. A bind
  passed by position, as in `SQLAlchemyRepository(bind, model_class=MyModel)`, raises a `TypeError`. A bind of
  the wrong kind raises `UnsupportedBindError`.
* `get_bind()` is replaced by `get_sync_bind()` and `get_async_bind()`, see
  [Replace `get_bind()` with the typed accessors](#replace-get_bind-with-the-typed-accessors).
* Reads commit instead of not committing. A custom read method that changes a model commits the change: v0
  discarded it. To refuse writes, use the repository in a unit of work with `transaction(read_only=True)`.
* Write methods flush before committing. The result is the same, but an integrity error is raised by the flush.
* Each call gets a new session, rather than one from a registry per thread or asyncio task, which kept every
  task's session in v0.
* A custom method is one transaction: the calls it makes on `self`, and its `_use_session()` blocks, share it.
  In v0, each was a transaction of its own. See
  [Custom repositories](repository/custom.md#methods-share-the-transaction).

Each call is a separate transaction: if the second of two calls fails, the first stays committed. When the
calls must succeed or fail together, declare the repository on a unit of work class, and use it on the object
yielded by `transaction()`:

```python
# v1, synchronous engines
class AppUnitOfWork(UnitOfWork):
    books = repository(BookRepository)

uow = AppUnitOfWork([sa_manager.get_sync_bind()])

with uow.transaction() as active_uow:
    active_uow.books.save(book)
    active_uow.books.save(other_book)
# both are committed here

# v1, asynchronous engines
class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)

uow = AppUnitOfWork([sa_manager.get_async_bind()])

async with uow.transaction() as active_uow:
    await active_uow.books.save(book)
    await active_uow.books.save(other_book)
# both are committed here
```

The unit of work has no session of its own, so you can create it once and share it between threads and
asyncio tasks. Repositories belong to one transaction: using `active_uow.books` after the block raises
`NoActiveTransactionError`, and so does `uow.books`.

Pass `active_uow` to the functions you call inside the block. Opening a second transaction of the same unit of work
there raises `TransactionAlreadyActiveError`.

The next examples are synchronous. With asynchronous engines, use `async with` and `await` in the same places.

### Repositories created with a session

The unit of work creates the session. Use `active_uow.use_session()` for your own statements:

```python
# v0
with sa_manager.get_session() as session, session.begin():
    BookRepository(session=session).save(book)
    session.execute(update(AuthorModel).values(active=True))

# v1
with uow.transaction() as active_uow:
    active_uow.books.save(book)
    with active_uow.use_session() as session:
        session.execute(update(AuthorModel).values(active=True))
```

Passing a session to a repository raises `InvalidConfigError`. Don't call `commit()` or `rollback()` on
that session: the unit of work does it.

### Units of work

Pass the bind in a list, and declare the repositories on the class instead of registering them by name:

```python
# v0
uow = UnitOfWork(sa_manager.get_bind())
uow.register_repository("books", BookRepository)
uow.register_repository("authors", SQLAlchemyRepository, AuthorModel)

with uow.transaction() as session:
    uow.repository("books").save(book)
    uow.repository("authors").save(author)
    session.execute(update(AuthorModel).values(active=True))

# v1
class AppUnitOfWork(UnitOfWork):
    books = repository(BookRepository)
    authors = repository(AuthorModel)

uow = AppUnitOfWork([sa_manager.get_sync_bind()])

with uow.transaction() as active_uow:
    active_uow.books.save(book)
    active_uow.authors.save(author)
    with active_uow.use_session() as session:
        session.execute(update(AuthorModel).values(active=True))
```

`transaction()` now yields an active copy of the unit of work, of the same class, instead of a session: the
repositories declared on the class are typed on it. Name it something other than `uow`, as the examples do with
`active_uow`: in a function that uses a module-level `uow`, `as uow` makes `uow` local to the whole function, and
`uow.transaction()` raises `UnboundLocalError`.

The old code fails in these ways:

* `UnitOfWork(bind)` raises `InvalidConfigError`, and `UnitOfWork(bind=bind)` raises a `TypeError`.
* `register_repository()` and `repository()` raise an `AttributeError`.
* `uow.transaction(True)` raises a `TypeError`. `read_only` is now keyword-only: use `read_only=True`.
* Using `active_uow` as a session, for example `active_uow.execute()`, raises an `AttributeError`.
* Importing `RepositoryNotFoundError` raises an `ImportError`. Remove the code that catches it.

`repository()` and `async_repository()` take one argument: the model, to use the generic repository, or your
repository class, which must set `_model`. A repository class without `_model` raises `InvalidModelError` when
the unit of work class is defined. When the repository needs more constructor arguments, declare it with a
factory:

```python
class AppUnitOfWork(UnitOfWork):
    books = RepositorySlot(lambda uow: BookRepository(uow=uow, clock=clock), is_async=False)
```

On an `AsyncUnitOfWork`, a lambda needs an annotated attribute with mypy older than 2.0, see
[Swap a repository](repository/uow.md#swap-a-repository).

### Custom repository methods

`self._get_session()` is now `self._use_session()`. Rename the calls, and drop the `commit` argument:

```python
# v0
class BookRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel

    def count(self) -> int:
        with self._get_session(commit=False) as session:
            return session.execute(self._count_query(self._find_query())).scalar_one()

# v1
class BookRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel

    def count(self) -> int:
        with self._use_session() as session:
            return session.execute(self._count_query(self._find_query())).scalar_one()
```

The old name raises an `AttributeError`. The `commit` argument has no replacement: the transaction commits when
the method returns with a bind, and belongs to the caller with `uow=`. A method that writes should
call `session.flush()` inside the block, as `save()` does.

`self._use_session()` raises `ConcurrentSessionError` if another task or thread is running an operation of the
same transaction. A custom method must not `yield` inside it. To read a large result in batches, use the new
`stream_find()`, or pass your own query to `self._stream()`, see [Read large results](repository/streaming.md) and
[methods that yield results](repository/custom.md#methods-that-yield-results).

Methods that only loaded relationships are no longer needed: name the relationships in `load=` instead, see
[Relationships](repository/relationships.md):

```python
# v0
class BookRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel

    def get_with_author(self, book_id: int) -> BookModel:
        stmt = self._find_query({"id": book_id}).options(joinedload(BookModel.author))
        with self._get_session(commit=False) as session:
            return session.execute(stmt).scalar_one()

# v1
books.get(1, load=["author"])
```

If most callers need the relationship, define eager loading in the model instead, such as
`relationship(lazy="joined")`. This is the recommended way, because `load=` makes a best effort decision on how to load
a relationship that has no eager mapping, unless the model
[says how](repository/relationships.md#choose-how-load-loads-a-relationship).

`self._model_pk()` now returns the name of the attribute in the model, not of the column in the table. They differ only
in models that rename their key, such as `number: Mapped[int] = mapped_column("id", primary_key=True)`. There, use the
result with `getattr(self._model, ...)`, and not in SQL text. `get_many()`, and `cursor_paginated_find()` without a
cursor, now work with these models: in v0 they raised an `AttributeError`. Cursor pages also work with composite keys.

`get_many()` accepts the same identifiers as `get()`, composite keys included: in v0 it raised a `NotImplementedError` for
these models. An identifier that doesn't match the primary key raises SQLAlchemy's `InvalidRequestError`, before any query
runs, instead of an error of the database. A dictionary instead of a list raises it too: in v0, `get_many({1: "a"})` read
the keys of the dictionary. Pass `list(...)` of it.

If your subclass overrides `cursor_paginated_find()` or uses `_cursor_paginated_query()`, see also
[Cursor pages](#cursor-pages).

If your subclass overrides `get()`, `get_many()`, `find()`, `paginated_find()` or `cursor_paginated_find()`, or a class
of yours implements `SQLAlchemyRepositoryInterface` or `SQLAlchemyAsyncRepositoryInterface`, add the new keyword-only
argument to these methods: `*, load: Iterable[str] | None = None`.

If your subclass has its own `__init__`, it must accept the active unit of work as the `uow` keyword and pass it on with
`super().__init__(uow=uow)`, because slots build repositories with `uow=`. To also allow repositories built with a
bind, accept `bind=` and pass it on too. Passing `session=` raises `InvalidConfigError`.

### Order of the parameters

The paginated methods now start with `search_params` and `order_by`, as `find()` does. `items_per_page` comes after them,
and is 50 by default:

```python
# v0
page = repo.paginated_find(20, 2, {"author_id": 1}, ["title"])

# v1
page = active_uow.books.paginated_find({"author_id": 1}, ["title"], 20, 2)
page = active_uow.books.paginated_find(
    search_params={"author_id": 1}, order_by=["title"], items_per_page=20, page=2
)
```

* **Name `items_per_page` in every call.** A call that still passes it first, such as `paginated_find(20)`, raises an
  `AttributeError`, because the number is read as `search_params`. Calls that name all their arguments work as before.
* **`_paginate_query_by_page()` swaps two numbers, with no error.** It was `(stmt, page, items_per_page)`, and is now
  `(stmt, items_per_page, page)`. Check each call in your custom methods: one that isn't updated returns the wrong rows.
* **Two parameters of the helpers have a new name.** `_count_query(query)` is now `_count_query(stmt)`, and
  `_fail_if_invalid_models(objects)` is now `_fail_if_invalid_models(instances)`. Only calls that name them change.
* **Pages larger than the limit no longer skip rows.** `paginated_find()` reduces `items_per_page` to `_max_query_limit`, 50
  by default. In v0, the pages after the first one still started as if they had the size you asked for.
* **Overrides and implementations of the interfaces** need the parameters in the new order.

### Cursor pages

`CursorReference` is replaced by a string, and `order_by` chooses the order. `is_before_cursor` is now `find_before_cursor`:

```python
# v0
page = repo.cursor_paginated_find(
    50, cursor_reference=CursorReference(column="created_at", value=last_created_at)
)
previous = repo.cursor_paginated_find(
    50, cursor_reference=page.page_info.start_cursor, is_before_cursor=True
)

# v1
page = active_uow.books.cursor_paginated_find(order_by=["created_at"])
page = active_uow.books.cursor_paginated_find(
    order_by=["created_at"], cursor=page.page_info.end_cursor
)
previous = active_uow.books.cursor_paginated_find(
    order_by=["created_at"], cursor=page.page_info.start_cursor, find_before_cursor=True
)
```

* **Columns with repeated values work.** In v0, some rows were skipped with no error. Order by any column: the primary key is
  added to it.
* **`start_cursor` and `end_cursor` are strings.** Send them to clients as they are, instead of a column and a value.
  The cursors that clients received from v0 are refused.
* **Repeat `search_params` and `order_by` with each cursor.** A cursor made for another query raises `InvalidCursorError`. To
  change the filters between pages, see [Change how cursors are encoded](repository/custom.md#change-how-cursors-are-encoded).
* **`total_items` is `None` unless you ask for it** with `count_total=True`, because counting is slow in large tables. v0
  always counted: add it to the calls that read `total_items`.
* **Pages can't start from a value of your choice**, such as `CursorReference(column="id", value=123)`. Write a
  [custom method](repository/custom.md) with the condition you need, such as `BookModel.id > 123`.
* **Custom methods:** `_cursor_paginated_query()` takes `search_params`, `order_by`, `items_per_page` and the cursor string, in
  this order, and the keyword `find_before_cursor`. Its result has
  more columns than the model: pass its rows to `_build_cursor_page()`, which returns the page with its cursors. See
  [Add cursor pages to a query](repository/custom.md#add-cursor-pages-to-a-query).
* **Overrides and implementations of the interfaces** need the new arguments of `cursor_paginated_find()`:
  `search_params`, `order_by`, `items_per_page` and `cursor`, in this order, and the keywords `load`, `find_before_cursor`
  and `count_total`.

### Check the type of identifiers

Pass `get()` an identifier of the same Python type as the primary key: an `int` for an integer key, a `str` for a text
key, a `UUID` for a UUID key. The same applies to each value of a composite key.

v0 sent the identifier with the type of the column, so some drivers accepted `get("1")` for an integer key. v1 sends
it with its own type, as `get_many()` already did. On PostgreSQL, a number sent as text, or text sent as a
number, raises SQLAlchemy's `ProgrammingError`. SQLite and MySQL still convert it, so tests that run on them don't find the problem.

Look for calls whose identifier comes from outside the application as text, such as URL parameters, message payloads,
command line arguments and environment variables, and convert it first:

```python
# v0
book = repo.get(request.path_params["book_id"])

# v1
book = active_uow.books.get(int(request.path_params["book_id"]))
```

Type checkers can't find these calls, because identifiers can be of any of these types.

### What behaves differently

* **Changed models are stored without calling `save()`.** This one raises no error. In v0, a repository created
  with a bind stored a changed model only if you passed it to `save()`. Now every model loaded in the block is
  tracked, and its changes are written by the next flush or by the commit:

    ```python
    one, two = active_uow.books.get(1), active_uow.books.get(2)
    two.title = "display only"
    one.title = "changed"
    active_uow.books.save(one)  # v0 stores only `one`, v1 stores both
    ```

    Use `uow.transaction(read_only=True)` for blocks that only read. Leaving such a block with unsaved changes
    raises `ReadOnlyTransactionError`.

    A transaction holds a database connection until its block ends, so keep blocks short. Unless the work must
    happen in a single transaction, the recommended pattern is to read in one transaction, run the domain logic
    outside any transaction, and write in a second one:

    ```python
    with uow.transaction(read_only=True) as active_uow:   # 1. read the data you need
        book = active_uow.books.get(1)

    book.title = book.title.strip()               # 2. domain logic, no connection held

    with uow.transaction() as active_uow:                 # 3. save the changes
        active_uow.books.save(book)
    ```

    Between the two blocks the model is detached. Its columns are loaded by default, but lazy loaded data, such as
    relationships and deferred columns, is not: load what step 2 needs in step 1, for example with
    `active_uow.books.get(1, load=["author"])`, because reading it later raises `DetachedInstanceError`. See
    [Relationships](repository/relationships.md). Don't load the same row again in step 3 before saving it: a block can't hold two
    copies of a row.

    Nothing locks the row between the two blocks, so a change made by someone else in the meantime is
    overwritten. Use a single read-write transaction when that matters, for example to lock rows with
    `SELECT ... FOR UPDATE`, or when the reads and the writes must see the same state of the database.

* **Reading a row twice in one block returns the same object.** In v0, a repository created with a bind returned
  a new object each time.
* **`get()` always runs a query.** In a v0 unit of work, a model that was already loaded came back without one. Now it
  flushes the pending changes and runs a `SELECT`, as the other methods do. The result is the same object, but a
  constraint error of a pending change can be raised there, and in a read-only transaction a changed model raises
  `ReadOnlyTransactionError`. If you already have the model, pass it on instead of calling `get()` again. See also
  [Check the type of identifiers](#check-the-type-of-identifiers).
* **A block can't hold two copies of a row.** If the block already loaded a row, saving a model of the same row
  loaded in an earlier block raises `InvalidRequestError`. Change the model loaded in the current block instead.
* **Calls in the same block are atomic.** Two `save()` calls on a repository created with a bind were two
  commits. In one block, if the second fails and the error leaves the block, the first is not saved either.
  Use two blocks to keep two commits.
* **Constraint errors are raised by the call.** `save()`, `save_many()`, `delete()` and `delete_many()` now
  flush, so an `IntegrityError` is raised there. In a v0 unit of work it was raised at the end of the block.
* **`save_many()` returns a list, and is annotated `list[MODEL]`.** In v0 it returned the same object it received,
  and was annotated `Iterable[MODEL]`. If a subclass overrides `save_many()`, make it return a list, and update its
  return type annotation to `list[MODEL]`. Do the same in classes that implement `SQLAlchemyRepositoryInterface` or
  `SQLAlchemyAsyncRepositoryInterface` without inheriting from them, for example a fake repository used in tests.
* **The interfaces have a new method, `stream_find()`.** Classes that implement `SQLAlchemyRepositoryInterface` or
  `SQLAlchemyAsyncRepositoryInterface` without inheriting from them need to add it. Classes that extend the
  repositories already have it.
* **Read-only transactions refuse writes.** With `uow.transaction(read_only=True)`, v0 discarded the changes
  without an error. Now `save()` raises `ReadOnlyTransactionError`.
* **One transaction can't be used by two tasks at the same time.** Calling repository methods of the same
  `active_uow` with `asyncio.gather()` raises `ConcurrentSessionError`. Open a transaction in each task instead.
  Lazy loads and `session.execute()` are checked too: `asyncio.gather()` of several `awaitable_attrs` is refused.
  Load the relationships with `load=`, or await them one after the other. Inside a `use_session()` block, a statement
  awaited in a child task is refused too, even alone: `asyncio.shield()`, a `TaskGroup`, and `asyncio.wait_for()` on
  Python 3.11 create one. For a time limit, use `async with asyncio.timeout()`.

To catch an error of a repository method that writes, and continue the transaction, use a savepoint around the
call. Catch the error outside the `savepoint()` block:

```python
# v0, where each call had its own transaction
repo.save(book)
try:
    repo.save(duplicate)
except IntegrityError:
    ...

# v1
with uow.transaction() as active_uow:
    active_uow.books.save(book)
    try:
        with active_uow.savepoint():
            active_uow.books.save(duplicate)
    except IntegrityError:
        ...  # `book` is committed at the end of the transaction
```

Without the savepoint, a constraint error of `save()` rolls back the whole transaction, and the block raises
`PendingRollbackError` when it ends. An error of a statement you run with `session.execute()` does the same on databases
that end the transaction after an error, such as PostgreSQL. SQLite and MySQL keep the rest of the transaction, and commit
it.

Other errors can leave part of the work done, and the commit stores it without an error. For example,
`delete_many([book, never_saved])` raises `InvalidRequestError` because `never_saved` is not in the database, but
`book` is already marked as deleted. If you catch the error without a savepoint, the commit deletes `book`.

`ModelNotFoundError` doesn't need a savepoint, because its query succeeded and found nothing.
