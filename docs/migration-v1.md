# Migrating from v0 to v1

/// admonition | Version 1 is in development
    type: warning

This page lists every change needed to upgrade from v0, and is updated until v1 is released.
///

Follow the steps in order. The migration has two parts, and each one ends with a checkpoint where the application works
and its tests pass:

| Part | What you do | Behaviour |
|---|---|---|
| [1. Move to the v1 API](#part-1-move-to-the-v1-api) | replace what was removed or renamed, and keep `Repository(bind=...)` | almost the same as v0 |
| [2. Move to units of work](#part-2-move-to-units-of-work) | choose where transactions start and end, one service at a time | changes, in ways you choose |

You can stop after part 1, because v1 supports repositories built with a bind. We recommend part 2, even for code that uses a
single repository. A unit of work types the repositories, lets the code decide where each transaction starts and ends, adds read-only
transactions and after-commit hooks, and can be replaced by `FakeUnitOfWork` in tests.

Each step has the same headings:

* **Find**: a search for the code affected. If it finds nothing, skip the step.
* **Change**: what to write instead.
* **Decide**: only where there is a choice. It gives a default, and says when to ask somebody who knows the application.
* **Check**: how to know that the step is done.

/// admonition | If you are a coding agent
    type: info

* Do the steps in order, and don't skip a check.
* Where a step says to ask the owner of the code, ask. If you can't, take the default and report it.
* Don't change what a test expects to make it pass, unless a step says that the behaviour changed.
* At the end, report every choice you made that this page doesn't cover.
///

## Part 1: move to the v1 API

v1 has no compatibility layer, so the tests fail from step 1 until checkpoint A. Meanwhile, use the check of each step and your
type checker.

### Step 0. Take stock

Know what has to change, and what worked before you started.

**Find.** Run this search from the root of the project. Replace `src tests` with the directories of your code here and in the next
steps, and include your Alembic directory:

```bash
grep -rnE --include='*.py' \
  -e 'sqlalchemy_bind_manager\._|RepositoryNotFoundError' \
  -e 'declarative_base|registry_mapper|get_mapper\(|clear_mappers' \
  -e '\.get_bind([^_s]|$)|dispose_engines' \
  -e '_get_session|paginated_find|_paginate_query_by_page|CursorReference|cursor_reference|is_before_cursor' \
  -e '_session_handler|_external_session|scoped_session' \
  -e 'UnitOfWork|register_repository|\.repository\(|\.transaction\(' \
  src tests
```

Look also outside the Python files: linter rules, documentation and instructions for coding agents can name the old modules.

**Check.** Run your tests, type checker and linter, and write down the results. You compare with them at each checkpoint.

### Step 1. Update the dependencies and the imports

v1 requires SQLAlchemy 2.0.38 or later, and also accepts 2.1. v0 accepted any 2.0 version, and no later one.

**Change** the dependencies:

* Require `sqlalchemy-bind-manager>=1,<2`, or `sqlalchemy-bind-manager[alembic]>=1,<2` if you use Alembic.
  Until v1 is released, allow pre-releases.
* If your project uses mypy, add it to your own development dependencies. v0 installed it with SQLAlchemy, and v1 doesn't.

**Change** the imports. Units of work have their own module, and everything you need is public:

| v0 | v1 |
|---|---|
| `from sqlalchemy_bind_manager.repository import UnitOfWork, AsyncUnitOfWork` | `from sqlalchemy_bind_manager.uow import UnitOfWork, AsyncUnitOfWork` |
| `from sqlalchemy_bind_manager._unit_of_work import ...` | `from sqlalchemy_bind_manager.uow import ...` |
| `from sqlalchemy_bind_manager._repository import ...` | `from sqlalchemy_bind_manager.repository import ...` |
| `from sqlalchemy_bind_manager._bind_manager import SQLAlchemyBind, SQLAlchemyAsyncBind` | `from sqlalchemy_bind_manager import SQLAlchemyBind, SQLAlchemyAsyncBind` |
| `SessionHandler`, `AsyncSessionHandler` | removed, see [step 4](#code-that-manages-the-sessions-of-v0) |
| `RepositoryNotFoundError` | removed, with the code that catches it, see [step 5](#step-5-update-the-units-of-work-you-have) |
| `CursorReference` | removed, see [step 4](#cursor-pages) |

Some private modules still exist in v1, so importing from them raises no error. Replace those imports anyway: private modules can
change without notice.

**Check.** This search finds nothing:

```bash
grep -rnE --include='*.py' 'sqlalchemy_bind_manager\._' src tests
```

### Step 2. Declare the models without the bind manager

The manager no longer creates a mapping registry. SQLAlchemy maps a class once per process, so a second manager in the same
process could not map the models again, and had no tables to give to Alembic.

/// warning | Do this after upgrading, not before

With v0, `get_bind_mappers_metadata()` returns only the tables of its own registry. If you move the models while you still use v0,
Alembic sees no tables, and `--autogenerate` can write a migration that drops all of them.
///

**Find**

```bash
grep -rnE --include='*.py' 'declarative_base|registry_mapper|get_mapper\(|clear_mappers|get_bind_mappers_metadata' src tests
```

**Change**

| v0 | v1 |
|---|---|
| `bind.declarative_base` | your own `DeclarativeBase` class |
| `bind.registry_mapper`, `sa_manager.get_mapper()` | your own `registry()` |
| `bind.registry_mapper.metadata` | `Base.metadata`, or `bind.metadata` if you provide it to the manager |

#### Declarative models

Create a base class, and pass its metadata to the manager:

```python
# v0
sa_manager = SQLAlchemyBindManager(config)

class BookModel(sa_manager.get_bind().declarative_base):
    ...

# v1
class Base(DeclarativeBase):
    pass

class BookModel(Base):
    ...

sa_manager = SQLAlchemyBindManager(config, metadata=Base.metadata)
```

#### Imperative models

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

If a long function maps many models, you can keep it: pass it your registry instead of the one of the manager, and make sure that it
runs only once in each process. Decorate it with [`functools.cache`](https://docs.python.org/3/library/functools.html#functools.cache),
so that calling it again has no effect:

```python
# v1
mapper_registry = registry()

@cache
def init_tables() -> None:
    books = Table("books", mapper_registry.metadata, Column("id", Integer, primary_key=True))
    mapper_registry.map_imperatively(BookModel, books)
```

Call it wherever v0 called it, and before creating a manager that gives its metadata to Alembic.

#### Multiple databases

Create one base class or registry for each bind that had its own models, and pass the metadata by bind name:

```python
sa_manager = SQLAlchemyBindManager(
    config={"default": default_config, "analytics": analytics_config},
    metadata={"default": Base.metadata, "analytics": AnalyticsBase.metadata},
)
```

#### Dependency injection containers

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

#### Alembic

`get_bind_mappers_metadata()` now returns the metadata you provide, and raises `InvalidConfigError` if a
bind has none. If a bind has no models, provide an empty `MetaData()`.

If your `env.py` is a copy of our v0 example, replace it with the one in
[Alembic integration](manager/alembic.md), which calls `run_migrations()` from
`sqlalchemy_bind_manager.alembic`. The migration logic now comes with the package, and fixes problems
of the example: it failed on Python 3.14 and with synchronous engines, and logged a `MissingGreenlet`
error at exit with asynchronous engines.

1. Install the package with its `alembic` extra: `sqlalchemy-bind-manager[alembic]`.
2. Keep in `env.py` what is specific to your application: logging, the import of your manager and of
   your models. Replace the rest with `run_migrations(sa_manager)`, including code you added to close the
   connections or to choose a pool.
3. Pass the options that your `env.py` gives to `context.configure()`, such as `compare_type`, as keyword
   arguments. Our v0 example had `render_as_batch=True`, which SQLite needs to alter tables and which affects only the
   new revisions you generate: keep it with `run_migrations(sa_manager, render_as_batch=True)`. If you set
   `USE_TWOPHASE = True`, add `use_twophase=True`.
4. Replace `script.py.mako` with the new one. Existing revision files keep working, because the
   functions they contain have the same names.
5. Add `revision_environment = true` to the Alembic configuration, so the new `script.py.mako` gets the
   bind names also for `alembic revision` without `--autogenerate`.
6. Rename binds whose name is not valid in a Python function name, such as `read-replica`: the
   revision files could not be generated for them anyway.

If your `env.py` declares its own models on `bind.declarative_base`, use a base class with the same
metadata instead:

```python
class Base(DeclarativeBase):
    metadata = sa_manager.get_bind_mappers_metadata()[name]
```

#### Tests

Remove the calls to `clear_mappers()` if your models are mapped only once. Their mapping is not
executed again, so the models would stay unmapped for the following tests. Each test can create its own
manager and use the same models. To create the tables, use `Base.metadata.create_all`, or the metadata of your registry.

Tests that don't need a database can use an empty configuration. Mapping the models and creating a
manager don't connect to a database.

**Check.** The search of this step finds only your own code, and no attribute or method in the v0 column. On a development database
that has all your migrations, `alembic check` proposes no changes. If it proposes to drop tables, the models were not imported or mapped
before `run_migrations()`.

### Step 3. Replace `get_bind()` and `dispose_engines()`

`get_bind()` could return a `SQLAlchemyBind` or a `SQLAlchemyAsyncBind`, so type checkers rejected its result where one specific
kind was required. Each of its replacements returns a precise type. `dispose_engines()` could not close the connections of
asynchronous engines, because closing them must be awaited.

**Find**

```bash
grep -rnE --include='*.py' '\.get_bind([^_s]|$)|dispose_engines' src tests
```

Ignore `session.get_bind()`. It belongs to SQLAlchemy, and doesn't change.

**Change** the calls to `get_bind()`. Most applications use only one kind of engine, so this is usually a search and replace:

| v0 | v1 |
|---|---|
| `sa_manager.get_bind()` for a synchronous engine | `sa_manager.get_sync_bind()` |
| `sa_manager.get_bind()` for an asynchronous engine (`async_engine=True`) | `sa_manager.get_async_bind()` |
| `sa_manager.get_bind("analytics")` | `sa_manager.get_sync_bind("analytics")` or `sa_manager.get_async_bind("analytics")` |
| `sa_manager.get_bind(name)` in code that handles both kinds | `sa_manager.get_binds()[name]` |
| `bind_manager.provided.get_bind.call()` in a `dependency-injector` container | `bind_manager.provided.get_async_bind.call()`, or `get_sync_bind` |

The accessor of the wrong kind raises `UnsupportedBindError`. With `get_binds()`, an unknown name raises a `KeyError`, instead of
`NotInitializedBindError`.

**Change** the calls to `dispose_engines()`. The manager is now a context manager, which disposes its engines when the block exits:

| Engines | v0 | v1 |
|---|---|---|
| Only synchronous | `sa_manager.dispose_engines()` | `with sa_manager:` |
| Asynchronous, or both kinds | `sa_manager.dispose_engines()` | `async with sa_manager:` |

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

Using `with` when there are asynchronous engines raises `UnsupportedBindError`. In an application with separate startup and shutdown
functions, see [how to enter the manager, with a FastAPI example](manager/config.md#bind-engines-lifecycle).

If your application never called `dispose_engines()`, no change is required, but we recommend to enter the
manager if you have asynchronous engines.

**Check.** The search finds only `session.get_bind()`. The old names raise an `AttributeError`, and type checkers report them, except
where the manager is typed as `Any` or is used through a container.

### Step 4. Update the repositories

A repository built with a bind still runs each call in a transaction of its own, committed before it returns. In this step you keep
it that way, and update how it is built and what its methods use. Leave the repositories of a unit of work, and those built with a
session, for [step 5](#step-5-update-the-units-of-work-you-have): the changes to custom methods below apply to them too.

#### Constructor

**Find** where repositories are built: your dependency injection container, factories, modules and tests.

**Change** the arguments to keywords. Every constructor parameter is now keyword-only: `bind=`, and `model_class=` for the generic
repository. A bind passed by position raises a `TypeError`.

```python
# v0
repo = SQLAlchemyRepository(sa_manager.get_bind(), model_class=BookModel)

# v1, synchronous engines
repo = SQLAlchemyRepository(bind=sa_manager.get_sync_bind(), model_class=BookModel)

# v1, asynchronous engines
repo = SQLAlchemyAsyncRepository(bind=sa_manager.get_async_bind(), model_class=BookModel)
```

A repository built with a bind holds no session. You can keep it in a service or in a `Singleton` of a container, and use it from several
threads or tasks.

If your subclass has its own `__init__`, it must accept `bind=` and pass it on with `super().__init__(bind=bind)`. If it is also used in
a unit of work, it must accept `uow=` too, and pass on whichever of the two it receives.

#### Code that manages the sessions of v0

v0 kept a session for each thread or asyncio task in a registry, and some applications have code to clean it. In v1 each call gets
a new session, closed when the call ends, and the registry doesn't exist.

**Find**

```bash
grep -rnE --include='*.py' '_session_handler|_external_session|scoped_session' src tests
```

**Change.** Delete that code and its tests. If a base class exists only for that, use `SQLAlchemyRepository` or
`SQLAlchemyAsyncRepository` instead.

#### Custom methods

**Find**

```bash
grep -rnE --include='*.py' '_get_session|_model_pk|_count_query|_fail_if_invalid_models|IntegrityError' src tests
```

**Change** `self._get_session()` to `self._use_session()`, and drop the `commit` argument:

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

The old name raises an `AttributeError`. The `commit` argument has no replacement: with a bind, the transaction commits when the method
returns, and in a unit of work it belongs to the caller.

Then check each custom method for these differences. Type checkers don't find the first four:

* **A method is one transaction.** The calls it makes on `self`, and its `_use_session()` blocks, share it. In v0, each was a
  transaction of its own. See [Methods share the transaction](repository/custom.md#methods-share-the-transaction).
* **Reads commit too.** A custom read method that changes a model commits the change: v0 discarded it.
* **A method that changes models** calls `session.flush()` inside its block, as `save()` does, so that errors are raised by the call.
  A method that only executes an `insert()`, `update()` or `delete()` doesn't need it.
* **A method that catches a database error and returns normally** raises `PendingRollbackError`, because the error ended the
  transaction of the method. Use a savepoint, and catch the error outside it. A method that raises another error instead needs no change.

    ```python
    # v0
    def add_once(self, book: BookModel) -> bool:
        try:
            self.save(book)
        except IntegrityError:
            return False
        return True

    # v1
    def add_once(self, book: BookModel) -> bool:
        try:
            with self._use_session() as session, session.begin_nested():
                self.save(book)
        except IntegrityError:
            return False
        return True
    ```

    In an asynchronous repository, write `async with` and `await self.save(book)`.

* **Every public method of an asynchronous repository must be `async`**, and every public method of a synchronous one must not be.
  Otherwise defining the class raises a `TypeError`. Start the name of a helper of the other kind with `_`.
* **A method must not `yield` inside `_use_session()`.** To read a large result in batches, use the new `stream_find()`, or pass your own
  query to `self._stream()`. See [Read large results](repository/streaming.md) and
  [methods that yield results](repository/custom.md#methods-that-yield-results).
* **`self._model_pk()` returns the name of the attribute in the model**, not of the column in the table. They differ only
  in models that rename their key, such as `number: Mapped[int] = mapped_column("id", primary_key=True)`. There, use the
  result with `getattr(self._model, ...)`, and not in SQL text.
* **Two parameters of the helpers have a new name.** `_count_query(query)` is now `_count_query(stmt)`, and
  `_fail_if_invalid_models(objects)` is now `_fail_if_invalid_models(instances)`. Only calls that name them change.

Methods that only loaded relationships are no longer needed: name the relationships in `load=` instead. You can replace them later:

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

#### Page parameters

The paginated methods now start with `search_params` and `order_by`, as `find()` does. `items_per_page` comes after them,
and is 50 by default.

**Find**

```bash
grep -rnE --include='*.py' 'paginated_find|_paginate_query_by_page' src tests
```

**Change.** Name the arguments in every call. Calls that already name all of them work as before:

```python
# v0
page = repo.paginated_find(20, 2, {"author_id": 1}, ["title"])

# v1
page = repo.paginated_find(
    search_params={"author_id": 1}, order_by=["title"], items_per_page=20, page=2
)
```

* A call that still passes `items_per_page` first, such as `paginated_find(20)`, raises an `AttributeError`, because the number is read as
  `search_params`.
* **`_paginate_query_by_page()` swaps two numbers, with no error.** It was `(stmt, page, items_per_page)`, and is now
  `(stmt, items_per_page, page)`. Type checkers can't find it, and a call that isn't updated returns the wrong rows.
* **Pages larger than the limit no longer skip rows.** `paginated_find()` reduces `items_per_page` to `_max_query_limit`, 50
  by default. In v0, the pages after the first one still started as if they had the size you asked for.

#### Cursor pages

`CursorReference` is replaced by a string, and `order_by` chooses the order. `is_before_cursor` is now `find_before_cursor`.

**Find**

```bash
grep -rnE --include='*.py' 'cursor_paginated|CursorReference|cursor_reference|is_before_cursor|start_cursor|end_cursor' src tests
```

**Change**

```python
# v0
page = repo.cursor_paginated_find(
    50, cursor_reference=CursorReference(column="created_at", value=last_created_at)
)
previous = repo.cursor_paginated_find(
    50, cursor_reference=page.page_info.start_cursor, is_before_cursor=True
)

# v1
page = repo.cursor_paginated_find(order_by=["created_at"])
page = repo.cursor_paginated_find(
    order_by=["created_at"], cursor=page.page_info.end_cursor
)
previous = repo.cursor_paginated_find(
    order_by=["created_at"], cursor=page.page_info.start_cursor, find_before_cursor=True
)
```

* **Columns with repeated values work.** In v0, some rows were skipped with no error. Order by any column: the primary key is
  added to it. Models with a composite key work too.
* **`start_cursor` and `end_cursor` are strings.** Send them to clients as they are, instead of a column and a value.
* **Repeat `search_params` and `order_by` with each cursor.** A cursor made for another query raises `InvalidCursorError`. To
  change the filters between pages, see [Change how cursors are encoded](repository/custom.md#change-how-cursors-are-encoded).
* **`total_items` is `None` unless you ask for it** with `count_total=True`, because counting is slow in large tables. v0
  always counted: add it to the calls that read `total_items`.
* **Custom methods:** `_cursor_paginated_query()` takes `search_params`, `order_by`, `items_per_page` and the cursor string, in
  this order, and the keyword `find_before_cursor`. Its result has
  more columns than the model: pass its rows to `_build_cursor_page()`, which returns the page with its cursors. See
  [Add cursor pages to a query](repository/custom.md#add-cursor-pages-to-a-query).

**Decide** where the cursor comes from:

* **From a page your application returned.** Use the new strings, as above. The cursors that clients received from v0 are refused:
  catch `InvalidCursorError`, and answer as you do for an invalid parameter, or start again from the first page.
* **From a value**, such as the id of the last item that the client has seen. v1 can't start from
  `CursorReference(column="id", value=123)`. By default, keep the contract with your clients, and write a
  [custom method](repository/custom.md) with the condition you need:

    ```python
    def find_after(self, last_id: int, limit: int) -> list[BookModel]:
        stmt = self._find_query(order_by=["id"]).where(BookModel.id > last_id).limit(limit)
        with self._use_session() as session:
            return list(session.execute(stmt).scalars())
    ```

    Ask the owner of the code before changing what clients send.

#### Identifiers

Pass `get()` an identifier of the same Python type as the primary key: an `int` for an integer key, a `str` for a text
key, a `UUID` for a UUID key. The same applies to each value of a composite key.

v0 sent the identifier with the type of the column, so some drivers accepted `get("1")` for an integer key. v1 sends
it with its own type, as `get_many()` already did. On PostgreSQL, a number sent as text, or text sent as a
number, raises SQLAlchemy's `ProgrammingError`. SQLite and MySQL still convert it, so tests that run on them don't find the problem,
and type checkers can't find it, because identifiers can be of any of these types.

**Find** the calls to `.get(` and `.get_many(` whose identifier comes from outside the application as text, such as URL parameters, message
payloads, command line arguments and environment variables.

**Change.** Convert it first:

```python
# v0
book = repo.get(request.path_params["book_id"])

# v1
book = repo.get(int(request.path_params["book_id"]))
```

`get_many()` now works with composite keys, where v0 raised a `NotImplementedError`, and with models that rename their key, where v0
raised an `AttributeError`. An identifier that doesn't match the primary key raises SQLAlchemy's `InvalidRequestError`, before any query
runs, instead of an error of the database. A dictionary instead of a list raises it too: in v0, `get_many({1: "a"})` read
the keys of the dictionary. Pass `list(...)` of it.

#### Overrides and other implementations

**Find** the subclasses that override a method of the repositories, and the classes that implement `SQLAlchemyRepositoryInterface` or
`SQLAlchemyAsyncRepositoryInterface` without inheriting from a repository, for example a fake repository used in tests. Look also for your own
protocols that repeat these methods.

**Change** the signatures:

| Method | v1 |
|---|---|
| `get()`, `get_many()`, `find()` | add `*, load: Iterable[str] \| None = None` |
| `paginated_find()` | `search_params`, `order_by`, `items_per_page`, `page`, and the keyword `load` |
| `cursor_paginated_find()` | `search_params`, `order_by`, `items_per_page`, `cursor`, and the keywords `load`, `find_before_cursor` and `count_total` |
| `save_many()` | returns a list, and is annotated `list[MODEL]`. In v0 it returned the same object it received, and was annotated `Iterable[MODEL]` |
| `stream_find()` | new. Only classes that don't inherit from a repository need to add it |

**Check.** The searches of this step find no v0 name and no call with the old order of arguments, and the type checker reports no error in
the repositories.

### Step 5. Update the units of work you have

If your application has no unit of work, and builds no repository with a session, go to [checkpoint A](#checkpoint-a).

In v1, `transaction()` yields an **active unit of work**: a copy of your class, with one session. Repositories are declared on the class,
so they are typed, and they work only on that copy.

**Find**

```bash
grep -rnE --include='*.py' 'UnitOfWork|register_repository|\.repository\(|\.transaction\(|session=' src tests
```

**Change**

| v0 | v1 |
|---|---|
| `UnitOfWork(bind)` | `UnitOfWork([bind])` |
| `register_repository()` | `books = repository(BookModel)` on the class, or `async_repository()` on an `AsyncUnitOfWork` |
| `uow.repository("books")` | `active_uow.books` |
| `with uow.transaction() as session:` | `with uow.transaction() as active_uow:` |
| statements on that `session` | `with active_uow.use_session() as session:` |
| `uow.transaction(True)` | `uow.transaction(read_only=True)` |
| `Repository(session=...)` | a repository declared on the unit of work, used as `active_uow.books` |
| `RepositoryNotFoundError` | removed: a repository that is not declared is an `AttributeError` |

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

With asynchronous engines, use `AsyncUnitOfWork`, `async_repository()`, `async with` and `await` in the same places.

Repositories built with a session become part of a unit of work too, which creates the session:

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

Code that uses `sa_manager.get_session()` without repositories doesn't change.

Don't call `commit()` or `rollback()` on the session of `use_session()`: the unit of work does it.

#### Use the object that `transaction()` yields

v0 code often ignores what `transaction()` yields, and uses the repositories of `uow`. In v1 that raises `NoActiveTransactionError`:

```python
# v0
with uow.transaction():
    uow.books.save(book)
    add_order(uow, book)

# v1
with uow.transaction() as active_uow:
    active_uow.books.save(book)
    add_order(active_uow, book)
```

Pass `active_uow` to the functions called inside the block. They keep their signature, because it is an object of the same class.

Name it something other than `uow`. In a function that uses a module-level `uow`, `as uow` makes `uow` local to the whole function, and
`uow.transaction()` raises `UnboundLocalError`.

#### Declare the repositories

`repository()` and `async_repository()` take one argument: the model, to use the generic repository, or your
repository class, which must set `_model`. A repository class without `_model` raises `InvalidModelError` when
the unit of work class is defined.

The declarations replace an `__init__` that only registers repositories, and the properties that only return
`cast(BookRepository, self.repository("books"))`. Delete both.

When the repository needs more constructor arguments, declare it with a factory. Its `__init__` must accept the active unit of work as the
`uow` keyword, and pass it on with `super().__init__(uow=uow)`:

```python
class AppUnitOfWork(UnitOfWork):
    books = RepositorySlot(lambda uow: BookRepository(uow=uow, clock=clock), is_async=False)
```

On an `AsyncUnitOfWork`, a lambda needs an annotated attribute with mypy older than 2.0, see
[Swap a repository](repository/uow.md#swap-a-repository).

#### Repositories chosen by name

Where the name is a literal, use the attribute. Where it is in a variable, use `getattr()`, with a type that lists the possible names:

```python
# v0
deleted = uow.repository(name).delete_all()

# v1
def delete_all(active_uow: AppUnitOfWork, name: Literal["books", "authors"]) -> int:
    deleted: int = getattr(active_uow, name).delete_all()
    return deleted
```

Type checkers don't check the result of `getattr()`. If the names are few, pass the repository to the function instead of its name.

#### A class that overrides `transaction()`

Yield the object that `super().transaction()` yields, and not its session. `read_only` is keyword-only:

```python
# v0
class AppUnitOfWork(UnitOfWork):
    @contextmanager
    def transaction(self, read_only: bool = False) -> Iterator[Session]:
        try:
            with super().transaction(read_only=read_only) as session:
                yield session
        except IntegrityError as error:
            raise DuplicateError from error

# v1
class AppUnitOfWork(UnitOfWork):
    books = repository(BookRepository)

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Generator[Self, None, None]:
        try:
            with super().transaction(read_only=read_only) as active_uow:
                yield active_uow
        except IntegrityError as error:
            raise DuplicateError from error
```

The asynchronous version has `@asynccontextmanager`, `async def`, `async with` and `AsyncGenerator[Self, None]`. Errors of the commit are
raised by `super().transaction()` too, so the override still catches them.

#### Code that joins the transaction of its caller

A method that opens a transaction only if its caller has none receives the caller's `active_uow`:

```python
# v0
def add_order(self, book_id: int, uow: AppUnitOfWork | None = None) -> None:
    owns_transaction = uow is None
    uow = uow or self._uow_factory()
    with uow.transaction() if owns_transaction else nullcontext():
        uow.orders.save(OrderModel(book_id=book_id))

# v1
def add_order(self, book_id: int, active_uow: AppUnitOfWork | None = None) -> None:
    if active_uow is not None:
        return self._add_order(active_uow, book_id)
    with self._uow_factory().transaction() as active_uow:
        self._add_order(active_uow, book_id)

def _add_order(self, active_uow: AppUnitOfWork, book_id: int) -> None:
    active_uow.orders.save(OrderModel(book_id=book_id))
```

Opening a second transaction of the same unit of work inside the block raises `TransactionAlreadyActiveError`.

#### Factories of units of work

In v0, a unit of work could not be shared, so many applications build a new one for each operation. Keep the factory in this part: each object
has its own transactions, as in v0. [Step 7](#step-7-move-one-service-at-a-time) replaces it with one shared object.

#### Protocols

If your domain describes the unit of work with a protocol, `transaction()` must return the object with the repositories, and the repositories
must be read-only properties:

```python
# v0
class BooksUnitOfWork(Protocol):
    @property
    def books(self) -> BookRepositoryInterface: ...

    def transaction(self, read_only: bool = False) -> AbstractContextManager[object]: ...

# v1
class BooksUnitOfWork(Protocol):
    @property
    def books(self) -> BookRepositoryInterface: ...

    def transaction(self, *, read_only: bool = False) -> AbstractContextManager[Self]: ...
```

With asynchronous engines, use `AbstractAsyncContextManager`. To describe the unit of work and the active one separately, see
[Depend on the repositories you use](repository/dependency_injection.md).

#### Tests

A mock or a fake unit of work must now yield an object with the repositories. One that yields a session or `None` breaks every service, because
they use `active_uow`. Two ways to fix it:

* Replace it with `FakeUnitOfWork` from `sqlalchemy_bind_manager.testing`, which builds a fake from your unit of work class, without a
  database and without patching. See [Testing](testing.md).
* Keep your own, for example because it is built from a protocol, and make `transaction()` yield the fake itself.

`FakeUnitOfWork` runs the real transactions, so it also finds nested ones and repositories used outside a block.

#### What fails, and how

* `UnitOfWork(bind)` raises `InvalidConfigError`, and `UnitOfWork(bind=bind)` raises a `TypeError`.
* `register_repository()` and `repository()` raise an `AttributeError`.
* `uow.transaction(True)` raises a `TypeError`.
* Using `active_uow` as a session, for example `active_uow.execute()`, raises an `AttributeError`.
* Passing a session to a repository raises `InvalidConfigError`.

These changes of behaviour can also affect the units of work you already have: writes in a read-only transaction now raise, one
transaction can't be used by two tasks at the same time, and constraint errors are raised by the call. Read
[What behaves differently](#what-behaves-differently) now if you have units of work.

**Check.** The search finds no v0 form of the table, and the type checker reports no error.

### Checkpoint A

The application uses the v1 API, and its repositories behave as before.

- [ ] The search of [step 0](#step-0-take-stock) finds only the v1 forms, and `session.get_bind()`.
- [ ] The type checker and the linter give the results you wrote down in step 0.
- [ ] All the tests pass. The tests you deleted only tested v0, such as the cleanup of its sessions.
- [ ] If you use Alembic, `alembic check` proposes no changes.

Commit. This is a good moment to release, before changing where transactions start and end.

## Part 2: move to units of work

In this part, code that keeps a repository built with a bind receives the unit of work instead, and decides where each transaction starts
and ends. This changes what is committed together, so move one service at a time, and review each one.

### Step 6. Choose where transactions start and end

With a bind, each call commits. In a unit of work, everything in the block commits together, or rolls back together. Choose the blocks
before you edit the code.

**Find** the code that keeps a repository, or receives one: constructor arguments, attributes such as `self._books`, FastAPI dependencies,
and the providers of a container that build a repository with `bind=`:

```bash
grep -rnE --include='*.py' 'bind=|Repository' src
```

**Decide.** Use this by default, for each use case, such as a request handler, a task or a command:

1. Read what you need in a read-only transaction.
2. Do the slow work outside any transaction: domain logic, and calls to other services.
3. Write everything in one transaction.

```python
with uow.transaction(read_only=True) as active_uow:   # 1. read
    book = active_uow.books.get(1)

book.title = clean_title(book.title)                  # 2. no connection held

with uow.transaction() as active_uow:                 # 3. write
    active_uow.books.save(book)
```

A use case that only reads has only the first block, and one that only writes has only the last. Don't keep one block open for the whole use
case: a transaction holds a database connection until its block ends.

The default isn't right for every use case. Use the last column instead when you find one of these:

| You find | Why the default is wrong | Do this |
|---|---|---|
| a write that must stay when a later one fails, such as a log of attempts or a payment already taken | one block rolls back both | ask the owner, and use one block for each commit |
| a write, then a call to another service, then another write | the order of the three can matter | keep two blocks, in the same order as v0 |
| an email, a message or a task sent after a write | it could be sent before the commit | send it after the block, or with `active_uow.after_commit()`, which an `AsyncUnitOfWork` accepts as a plain or an `async` function |
| `SELECT ... FOR UPDATE`, or a value computed from what was just read, such as a balance | somebody can change the row between the two blocks | read and write in one block |
| reads that must see the same state of the database | another commit can happen between two blocks | read in one block |

When you can't tell if two commits are intentional, ask the owner of the code. If you can't ask, keep the commits of v0, with one block
for each, and report it.

**Check.** For each service, you know its blocks, and which calls of v0 are now in the same transaction.

### Step 7. Move one service at a time

**Change** first the unit of work. Declare every repository of the application on one class, and create it once. The unit of work holds no
session, so threads and asyncio tasks can share it. In a container, this replaces the providers of the repositories:

```python
# before: part 1
class Container(DeclarativeContainer):
    bind_manager = Singleton(SQLAlchemyBindManager, ...)
    books = Singleton(BookRepository, bind=bind_manager.provided.get_async_bind.call())
    orders = Singleton(OrderRepository, bind=bind_manager.provided.get_async_bind.call())
    checkout_service = Singleton(CheckoutService, books=books, orders=orders)

# after
class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)
    orders = async_repository(OrderRepository)

class Container(DeclarativeContainer):
    bind_manager = Singleton(SQLAlchemyBindManager, ...)
    unit_of_work = Singleton(
        AppUnitOfWork, binds=List(bind_manager.provided.get_async_bind.call())
    )
    checkout_service = Singleton(CheckoutService, uow=unit_of_work)
```

`List` is a provider of `dependency-injector`. Without a container, a module-level `uow = AppUnitOfWork([bind])` works the same way, and so
does a FastAPI dependency that returns it:

```python
def get_uow() -> AppUnitOfWork:
    return uow

@app.post("/books/{book_id}/checkout")
async def checkout(book_id: int, uow: Annotated[AppUnitOfWork, Depends(get_uow)]) -> OrderResponse:
    order = await CheckoutService(uow).checkout(book_id)
    return OrderResponse.model_validate(order, from_attributes=True)
```

The dependency returns the unit of work, and doesn't open the transaction: the service does.

**Change** then each service. It receives the unit of work, opens the transaction, and uses the repositories of `active_uow`:

```python
# before: three transactions
class CheckoutService:
    def __init__(self, books: BookRepository, orders: OrderRepository) -> None:
        self._books = books
        self._orders = orders

    async def checkout(self, book_id: int) -> OrderModel:
        book = await self._books.get(book_id)
        book.available = False
        await self._books.save(book)
        return await self._orders.save(OrderModel(book_id=book_id))

# after: one transaction
class CheckoutService:
    def __init__(self, uow: AppUnitOfWork) -> None:
        self._uow = uow

    async def checkout(self, book_id: int) -> OrderModel:
        async with self._uow.transaction() as active_uow:
            book = await active_uow.books.get(book_id)
            book.available = False
            await active_uow.books.save(book)
            return await active_uow.orders.save(OrderModel(book_id=book_id))
```

* **Never keep a repository of `active_uow`**, or `active_uow` itself, in an attribute. They stop working when the block ends, and raise
  `NoActiveTransactionError`.
* **Pass `active_uow` to the functions called inside the block**, instead of repositories or the unit of work.
* **A service called inside the block of another one** can't open a transaction of the same unit of work:
  `TransactionAlreadyActiveError`. Give it a function that receives `active_uow`, as in
  [step 5](#code-that-joins-the-transaction-of-its-caller), or call it after the block.
* **Don't call a repository built with a bind inside the block.** It runs in a second, independent transaction: it doesn't see what the block
  has written, and stays committed if the block rolls back.
* **Code that runs in parallel** needs a transaction for each task, see [Concurrency](repository/uow.md#concurrency).
* **Factories of units of work** aren't needed anymore: replace `self._uow_factory()` with the shared `self._uow`. Look first for blocks that
  were nested with a second object. They now raise `TransactionAlreadyActiveError`. If the inner one must commit by itself, such as an audit
  row, keep a second unit of work for it.

To depend only on the repositories that the service uses, type the argument with a protocol, see
[Depend on the repositories you use](repository/dependency_injection.md).

**Change** the tests of the service. `FakeUnitOfWork` replaces the database, and its `repos` are the mocks that the test passed to the
constructor before:

```python
async def test_checkout() -> None:
    fake = FakeUnitOfWork(AppUnitOfWork)
    book = BookModel(id=1, available=True)
    fake.repos.books.get.return_value = book

    await CheckoutService(fake.uow).checkout(book_id=1)

    assert not book.available
    fake.repos.books.save.assert_awaited_once_with(book)
    assert fake.commits == 1
```

Code that still receives a repository is tested with a mock built by `create_autospec`. See [Testing](testing.md).

**Check**, for each service: it keeps no repository, its tests pass, and you did [step 8](#step-8-review-the-changes-that-raise-no-error) on it.
Then commit, and take the next one. When no service uses a provider built with `bind=`, delete it.

### Step 8. Review the changes that raise no error

In a unit of work, all the models of a block belong to one session. Some code that was right with one transaction for each call now does
something else, and neither the type checker nor, in most cases, the tests find it.

**Find** and **change.** Read every block you created, and look for these. The last column tells if an error is raised when the code runs:

| Look for | What happens now | Do this | Error |
|---|---|---|---|
| a model changed and not saved, for example to format a value for display | the change is stored | use `read_only=True` if the block only reads, otherwise change a copy, or a DTO | no, except in a read-only block |
| two writes that were two commits | both are rolled back if the second fails | use two blocks, if the first must stay | no |
| the same row read twice, for example to compare it with its old values | both variables are the same object, so the comparison is always equal | keep the old values before the change | no |
| a model of a previous block, saved after the block has read the same row | the block can't hold two copies of a row | change the model of the current block | `InvalidRequestError` |
| `except` around a write, inside the block | the error ends the transaction | use a [savepoint](#continue-after-a-failed-write) | `PendingRollbackError` at the end of the block |
| `except` around `delete_many()` or a method with several writes, inside the block | the part already done is committed | use a [savepoint](#continue-after-a-failed-write) | no |
| `asyncio.gather()`, a `TaskGroup` or `asyncio.wait_for()` inside the block | one transaction can't be used by two tasks | a transaction for each task, or one call after the other | `ConcurrentSessionError` |
| a relationship or a deferred column read after the block | it can't be loaded | load it in the block, with `load=["author"]` | `DetachedInstanceError` |
| an email, a message or a task sent inside the block | it is sent even if the commit fails | send it after the block, or use `after_commit()` | no |

To find the candidates:

```bash
grep -rnE --include='*.py' -A 30 '\.transaction\(' src
```

**Decide.** For the rows without an error, take the third column only if you are sure of what the code intends. Otherwise ask its owner.

**Check.** Every row was compared with every block. For each row without an error that applied, add a test that fails if the block is wrong, with
a real database: mocks can't reproduce it.

### Checkpoint B

The application decides where its transactions start and end.

- [ ] No service keeps a repository. This search finds only the code you chose to leave with a bind:

    ```bash
    grep -rnE --include='*.py' 'bind=' src
    ```

- [ ] No repository built with a bind is called inside a `transaction()` block.
- [ ] The type checker, the linter and all the tests give the results of step 0.
- [ ] The choices that you couldn't confirm with the owner of the code are written down, for example in the pull request.

## What behaves differently

The details of the changes in behaviour, for the steps that link here.

### Repositories built with a bind

| | v0 | v1 |
|---|---|---|
| A write (`save`, `save_many`, `delete`, `delete_many`) | its own transaction, committed before the call returns, rolled back if it fails | the same |
| A read (`get`, `get_many`, `find`, `paginated_find`, `cursor_paginated_find`) | its own transaction, never committed | its own transaction, committed: with no writes, the database is left the same |
| A custom method | each operation inside it, its own transaction | one transaction for the whole method |
| Returned models | detached, with their loaded attributes readable | the same |
| Two calls | two transactions | the same |
| The session | one for each thread or asyncio task, kept in a registry | a new one for each call |

Write methods flush before committing. The result is the same, but an integrity error is raised by the flush.

### Units of work

* **Changed models are stored without calling `save()`.** With a bind, a changed model is stored only if you pass it to `save()`. In a block,
  every model loaded is tracked, and its changes are written by the next flush or by the commit:

    ```python
    one, two = active_uow.books.get(1), active_uow.books.get(2)
    two.title = "display only"
    one.title = "changed"
    active_uow.books.save(one)  # with a bind, only `one` is stored. In a block, both are
    ```

* **Models are detached after the block.** Their columns are loaded by default, but lazy loaded data, such as relationships and deferred
  columns, is not: load what you need in the block, for example with `active_uow.books.get(1, load=["author"])`, because reading it later raises
  `DetachedInstanceError`. See [Relationships](repository/relationships.md).
* **Nothing locks a row between two blocks**, so a change made by someone else in the meantime is overwritten. Use a single read-write
  transaction when that matters.
* **Reading a row twice in one block returns the same object.** With a bind, each call returns a new object.
* **A block can't hold two copies of a row.** If the block already loaded a row, saving a model of the same row
  loaded in an earlier block raises `InvalidRequestError`. Change the model loaded in the current block instead, or don't load the row again
  before saving.
* **`get()` always runs a query.** In a v0 unit of work, a model that was already loaded came back without one. Now it
  flushes the pending changes and runs a `SELECT`, as the other methods do. The result is the same object, but a
  constraint error of a pending change can be raised there, and in a read-only transaction a changed model raises
  `ReadOnlyTransactionError`. If you already have the model, pass it on instead of calling `get()` again.
* **Calls in the same block are atomic.** If the second of two calls fails and the error leaves the block, the first is not saved either.
* **Constraint errors are raised by the call.** `save()`, `save_many()`, `delete()` and `delete_many()` now
  flush, so an `IntegrityError` is raised there. In a v0 unit of work it was raised at the end of the block.
* **Read-only transactions refuse writes.** With `uow.transaction(read_only=True)`, v0 discarded the changes
  without an error. Now `save()` raises `ReadOnlyTransactionError`, and so does leaving the block with unsaved changes.
* **One transaction can't be used by two tasks at the same time.** Calling repository methods of the same
  `active_uow` with `asyncio.gather()` raises `ConcurrentSessionError`. Open a transaction in each task instead.
  Lazy loads and `session.execute()` are checked too: `asyncio.gather()` of several `awaitable_attrs` is refused.
  Load the relationships with `load=`, or await them one after the other. Inside a `use_session()` block, a statement
  awaited in a child task is refused too, even alone: `asyncio.shield()`, a `TaskGroup`, and `asyncio.wait_for()` on
  Python 3.11 create one. For a time limit, use `async with asyncio.timeout()`.

### Continue after a failed write

To catch an error of a repository method that writes, and continue the transaction, use a savepoint around the
call. Catch the error outside the `savepoint()` block:

```python
# with a bind, where each call has its own transaction
repo.save(book)
try:
    repo.save(duplicate)
except IntegrityError:
    ...

# in a unit of work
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
