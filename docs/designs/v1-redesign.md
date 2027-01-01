# V1 redesign: typed, explicit unit of work

This document describes the planned redesign of session and transaction management
for the V1 release. V1 is a new major version and a clean break: the current session, unit of
work and repository construction APIs are replaced, not deprecated.

The short version: **the repository stops deciding when to commit.** A unit of work declares its
repositories as typed class attributes, and can be created once and shared. Its `transaction()`
method is the only way to run a transaction, and each call gets its own session:

```python
class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)                     # SQLAlchemyAsyncRepository[BookModel]
    orders = async_repository(OrderRepository)              # OrderRepository, sets _model

uow = AppUnitOfWork([bind])                                 # can be global

async with uow.transaction() as active_uow:
    book = await active_uow.books.get(1)                            # BookModel
    await active_uow.orders.save(OrderModel(book_id=book.book_id))
    active_uow.after_commit(publish_order_created)
```

/// note | This replaces an earlier plan

The first version of this document proposed an application-lifetime `TransactionScope`,
found by repositories through a `ContextVar`. See
[Why not an ambient transaction scope?](#design-decisions) for what changed.
///

## Goals

- Short write transactions owned by the application layer, not by the HTTP request, so
  slow I/O can happen outside them.
- Atomic operations across several domains of a monolith, sharing one transaction.
- Domain code that is typed and does not depend on SQLAlchemy.
- Side effects (events, jobs) dispatched only after the commit succeeded.

**Non-goals:** cross-bind or distributed transactions, and an outbox implementation.

## Why change

Today there are three ways to manage a transaction, and which one you get is decided by
a constructor argument:

```python
SQLAlchemyRepository(bind=...)      # a session per operation, repository commits
UnitOfWork(bind).transaction()      # a session per block, unit of work commits
SQLAlchemyRepository(session=...)   # undocumented; the caller owns everything
```

That choice silently changes the contract of the methods you call.

### `save()` means two different things

With a bind, `save()` returns a model with its primary key populated. With an external
session it does not, because the repository calls `session.add()` without flushing:

```python
with uow.transaction():
    model = repo.save(my_model)
    model.model_id            # None

model.model_id                # 2 - only after the block committed
```

Same method, same signature, same `-> MODEL` return type. Code cannot be written to work
in both modes. It also means an `IntegrityError` surfaces at the end of the transaction
rather than at the call that caused it.

### Operations cannot be composed

Two `save()` calls against a bind-constructed repository are two transactions. If the
second fails, the first stays committed. There is no way to opt into atomicity without
switching to a different class entirely.

### Some read methods committed

/// admonition | Fixed ahead of this redesign
    type: success

This one was self-contained and shipped separately in
[#94](https://github.com/febus982/sqlalchemy-bind-manager/pull/94). It is recorded here
because it illustrates the underlying problem: the repository deciding when to commit.
Under the new model it cannot recur, because the repository has no commit path at all.
///

The repository already had the mechanism to avoid this. `_get_session(commit=False)`
resolves to `SessionHandler.get_session(read_only=True)`, which skips the commit, and
`get()` and `get_many()` used it correctly.

The three `find` variants simply never passed the flag, so they took the default
`commit=True` path and committed a read:

```text
save():                  BEGIN, FLUSH, COMMIT
get():                   BEGIN                <- commit=False, correct
get_many():              BEGIN                <- commit=False, correct
find():                  BEGIN, COMMIT        <- flag not passed
paginated_find():        BEGIN, COMMIT        <- flag not passed
cursor_paginated_find(): BEGIN, COMMIT        <- flag not passed
```

The fix was to pass `commit=False` at those three call sites in each of the sync and
async repositories.

### A unit of work registered once and used per request is broken

`register_repository()` captures a session at registration time, while `transaction()`
resolves one again at call time. Register at startup and use from a request, and they are
different sessions:

```text
repo session is the transaction session: False
InvalidRequestError: Autobegin is disabled on this Session
```

This fails for `UnitOfWork` across threads and `AsyncUnitOfWork` across asyncio tasks —
which is the natural way to wire either into a web framework.

### The async session registry grows without bound

`AsyncSessionHandler` scopes sessions on `asyncio.current_task` and never calls
`remove()`, so both the `AsyncSession` and the `Task` handle are retained forever:

```text
after  50 requests: registry holds  50 sessions
after 100 requests: registry holds 100 sessions
after 150 requests: registry holds 150 sessions
```

/// warning | The current documentation makes this worse

`Components life cycle` advises storing repositories in global variables, which is
exactly the usage that triggers the retention.
///

### Repositories in a unit of work are stringly typed

`uow.repository("name")` takes a string and returns an untyped generic. A typo is a runtime
error, and neither the type checker nor the editor knows which models or custom methods the
repository offers.

## The new model

```text
SQLAlchemyBindManager     engines, pools, config          application lifetime
        |  get_sync_bind() / get_async_bind()
        v
UnitOfWork                binds, declared repositories    as long as you like,
AsyncUnitOfWork           no session                      safe to share
        |  transaction()
        v
same class, active        one session, one transaction,   one `with` block
                          after-commit hooks
        |  typed attribute, built on first access
        v
SQLAlchemyRepository      queries, model mapping          same as its transaction
SQLAlchemyAsyncRepository never begins, commits or closes
```

The sync and async APIs mirror each other. Examples are async unless stated otherwise.

### Bind manager

The manager owns engines and sessions, and no longer takes part in mapping the models. Two typed
accessors replace `get_bind()`:

```python
bind = sa_manager.get_sync_bind()               # SQLAlchemyBind
bind = sa_manager.get_async_bind("analytics")   # SQLAlchemyAsyncBind
```

`get_bind()` returned a union of the two bind types, so passing its result to a unit of work
did not type check. The new methods raise `UnsupportedBindError` if the named bind is of
the other kind. `get_bind()` is removed from the public API. Code that handles both kinds, such as an
Alembic environment, uses `get_binds()`.

#### Models and metadata

Models are plain SQLAlchemy, mapped by the application, usually at module level. The manager receives
their metadata, and only uses it to answer `get_bind_mappers_metadata()`:

```python
class Base(DeclarativeBase): ...

class BookModel(Base): ...

sa_manager = SQLAlchemyBindManager(config, metadata=Base.metadata)
```

- With several binds, `metadata` is a dictionary by bind name, like `config`. Several binds can share
  the same metadata, for example a main database and a replica.
- `metadata` is optional, and engines and sessions work without it. `get_bind_mappers_metadata()`
  raises `InvalidConfigError` if a configured bind has none, so Alembic never sees a database without
  tables by mistake.
- Metadata for a bind that is not configured is ignored, so an application can always pass its
  metadata, even in tests that configure no database.
- The binds expose it as `bind.metadata`. `bind.declarative_base`, `bind.registry_mapper` and
  `get_mapper()` are removed.

See [Why does the application own the mapping?](#design-decisions)

### Unit of work

```python
class AsyncUnitOfWork:
    def __init__(self, binds: Sequence[SQLAlchemyAsyncBind]) -> None: ...

    @asynccontextmanager
    async def transaction(self, *, read_only: bool = False) -> AsyncIterator[Self]: ...

    # available on the object yielded by transaction()
    @asynccontextmanager
    async def use_session(self) -> AsyncIterator[AsyncSession]: ...

    @asynccontextmanager
    async def savepoint(self) -> AsyncIterator[None]: ...

    def after_commit(self, hook: Callable[[], Awaitable[None] | None]) -> None: ...
```

`UnitOfWork` is the sync mirror: `with` instead of `async with`, and hooks are
`Callable[[], None]`.

- The constructor takes a **list of binds**, which in V1 must contain exactly one. An empty
  list, more than one bind, or a bare bind raises `InvalidConfigError`. Writing to several
  databases needs two-phase commit, see [Limitations](#limitations).
- The object you construct only holds binds. It is cheap to create, has no session, and can be
  shared by threads and asyncio tasks.
- `transaction()` yields a **new object of the same class** that owns one session and one
  transaction, so `active_uow.books` is as precisely typed as the class declares it. The session is a
  **plain** one, created from the bind's `session_class`. There is no session registry.
- `use_session()` is the escape hatch for raw SQL and bulk operations: it yields the transaction's
  session for one operation, under the [concurrency guard](#concurrency), the same way repositories
  get it. It belongs to the same transaction, so it composes rather than bypasses. Never `yield`
  inside its block. There is no unguarded `session` property: it would be a second way to reach
  the session, and the one that lets two tasks use it at once.
- Using `use_session()`, `savepoint()`, `after_commit()` or any repository on an object without an
  active transaction raises `NoActiveTransactionError`. That covers the shared object, and `active_uow`
  after its block. The message says to use the object yielded by `transaction()`.

#### The active unit of work

There is one class, with two kinds of objects:

| | The unit of work you create | The object yielded by `transaction()` |
|---|---|---|
| Called in the examples | `uow` | `active_uow` |
| Lifetime | the application, shared by threads and tasks | one `transaction()` block |
| Session, repositories, hooks, savepoints | raise `NoActiveTransactionError` | available until the block ends |
| `transaction()` | opens a transaction; refused with `TransactionAlreadyActiveError` inside a block of the same unit of work | the same: a second unit of work gives an independent transaction |

The yielded object is an active copy of the unit of work, not a separate transaction class, so the
repositories declared on the application's unit of work stay typed on it. Pass it to the code that
runs inside the block, and repositories take it as `uow=`.

/// details | Why `active_uow`, and not `uow` or `tx`
    type: tip

- `tx` suggests a separate transaction object, with its own class and members. There is none.
- `as uow` in a function that uses a module-level `uow` makes `uow` local to the whole function, so
  `uow.transaction()` raises `UnboundLocalError` before the block starts (ruff reports it as F823).
  At module level, it replaces the shared object with a copy that is inactive after the block.
- `as _uow` reads as an unused variable, and ruff's RUF052, in preview, flags reading it.
///

These are the same API, so use whichever suits the application:

```python
uow = AppUnitOfWork([bind])                             # module global, or container singleton
async with uow.transaction() as active_uow: ...

async with AppUnitOfWork([bind]).transaction() as active_uow: ...   # one-liner, for scripts and tests
```

/// details | Implementation note
    type: tip

`transaction()` yields a shallow copy of the unit of work with its own session, repository cache
and hooks. It does not call `__init__` again, so subclasses can take extra constructor arguments.
///

### Repository slots

`repository()` and `async_repository()` declare a repository on a unit of work class. They
take one argument, a mapped model or a repository class that sets `_model`, so the model is
given in exactly one place. They return a descriptor, so the attribute has a precise static type:

```python
@overload
def async_repository(target: type[R]) -> RepositorySlot[R]: ...  # R bound to BaseRepository
@overload
def async_repository(target: type[M]) -> RepositorySlot[SQLAlchemyAsyncRepository[M]]: ...
```

They are exported, with `RepositorySlot`, `UnitOfWork` and `AsyncUnitOfWork`, from
`sqlalchemy_bind_manager.uow`.

- **Lazy.** A repository is built on first access. A transaction that never touches
  `orders` never builds an `OrderRepository`.
- **Cached per transaction.** `active_uow.books is active_uow.books`.
- **Replaceable by subclassing.** Redeclaring the attribute on a subclass replaces the slot.
  This is the supported way to swap a repository in an integration test. There is no
  override API.
- **Extensible.** When a repository needs extra constructor arguments, or a generic custom
  repository is used for one model, use the underlying class with a factory:

  ```python
  def build_orders(uow: AsyncUnitOfWork) -> OrderRepository:
      return OrderRepository(uow=uow, clock=clock)


  class AppUnitOfWork(AsyncUnitOfWork):
      orders = RepositorySlot(build_orders, is_async=True)
  ```

  A lambda works too. With mypy older than 2.0, an async lambda also needs the attribute to be
  annotated, otherwise mypy reports a false `arg-type` error:

  ```python
  class AppUnitOfWork(AsyncUnitOfWork):
      orders: RepositorySlot[OrderRepository] = RepositorySlot(
          lambda uow: OrderRepository(uow=uow, clock=clock), is_async=True
      )
  ```

Mistakes fail as early as possible:

| Mistake | Raises | When |
|---|---|---|
| async slot on a sync unit of work, or the reverse | `TypeError` | class creation |
| slot named like a unit of work member, such as `use_session` | `TypeError` | class creation |
| a model that is not mapped, or a repository class without a mapped `_model` | `InvalidModelError` | slot declaration |
| an async repository class in `repository()`, or the reverse | `TypeError` | slot declaration |

/// details | Two implementation notes
    type: tip

The class creation checks belong in the unit of work's `__init_subclass__`, not in the
descriptor's `__set_name__`: Python 3.11 wraps anything raised from `__set_name__` in a
`RuntimeError`.

mypy can't tell whether a repository class sets `_model`, because `BaseRepository` declares it,
so a missing `_model` is caught when the slot is declared, at import time.
///

### Repository

```python
class SQLAlchemyAsyncRepository(Generic[MODEL], BaseRepository[MODEL]):
    def __init__(
        self,
        *,
        uow: AsyncUnitOfWork | None = None,
        model_class: type[MODEL] | None = None,
        bind: SQLAlchemyAsyncBind | None = None,
    ) -> None: ...

    async def save(self, instance: MODEL) -> MODEL:
        self._fail_if_invalid_models([instance])
        async with self._use_session() as session:
            session.add(instance)
            await session.flush()
        return instance

    async def save_many(self, instances: Iterable[MODEL]) -> list[MODEL]:
        instances = list(instances)         # validation would consume a generator
        ...
```

The repository holds the transaction it was given with `uow=`, as `self._uow`, not a session. Its
methods follow one rule everywhere:

- **never** begin, commit, roll back or close
- **always** flush on write (`save`, `save_many`, `delete`, `delete_many`), so primary keys
  are populated and integrity errors raise at the call site
- reads neither commit nor flush beyond SQLAlchemy's autoflush

A repository built with `bind=` holds a unit of work of its own in `self._uow` instead, and the bind
in `self._bind`, which is `None` otherwise. Its public methods then run in transactions of their
own, see [Repositories built with a bind](#repositories-built-with-a-bind).

`save_many()` and `delete_many()` turn their input into a list before validating it. Today,
validation consumes a generator, so nothing is saved or deleted and no error is raised.

`SQLAlchemyRepositoryInterface` and `SQLAlchemyAsyncRepositoryInterface` gain `stream_find()`, see
[Methods that yield results](#methods-that-yield-results). Every method that returns models gains the
`load` parameter, see [Loading relationships](#loading-relationships).

The methods that find models start with the same parameters, `search_params` and `order_by`, followed by those of the
page: `items_per_page`, then `page` or `cursor`. Options are keyword-only, so that a call never contains an unexplained
`True` ([#191](https://github.com/febus982/sqlalchemy-bind-manager/issues/191)). `items_per_page` is 50 by default,
because it follows optional parameters.

#### Loading relationships

The data a caller needs must be loaded before the transaction ends, and async sessions can't load it
lazily even before that. Every method that returns models from a query takes the names of the
relationships to load:

```python
book = await active_uow.books.get(1, load=["author.publisher", "tags"])
```

`load: Iterable[str] | None = None` is a keyword-only parameter of `get()`, `get_many()`, `find()`,
`stream_find()`, `paginated_find()` and `cursor_paginated_find()`, sync and async, in the repositories
and in their interfaces. A dot loads a relationship of a related model.

The caller says which data it needs, and the repository decides how to fetch it. Callers and
interfaces contain no SQLAlchemy types, as with `search_params` and `order_by`, so a repository that
doesn't use SQLAlchemy can implement the same interface.

The model decides the strategy, separately for each name in a path. The first row that matches applies:

| The relationship is mapped as | Strategy |
|---|---|
| `lazy="dynamic"` or `"write_only"` | none: it raises `InvalidConfigError`, because SQLAlchemy can't load them eagerly |
| `info={"bind_manager.load_strategy": ...}` | the one it says, `"joined"` or `"selectin"`. Any other value raises `InvalidConfigError` |
| `lazy="joined"`, `"selectin"` or `"subquery"` | the one of the mapping |
| anything else, such as `"select"`, the default, `"raise"` or `"immediate"`, to an object the model has a foreign key to | `joinedload()` |
| the same, to a collection, or to a single object that has the foreign key | `selectinload()` |

`lazy=` says both when a relationship is loaded and how, so it can't express "join it, but only when asked".
`"bind_manager.load_strategy"` says only how `load` loads it. SQLAlchemy ignores `info`, so plain queries don't change.

- The key has a prefix because `info` is shared with the application and other libraries, and unknown values raise.
- It is a plain dictionary key, not a function of this library, so that models don't have to import it. The cost is that
  a misspelled key is ignored: the best effort applies, which can cost a query but loads the right data.
- It wins over an eager mapping, so that it always means the same: the mapping is for the other queries.
- `"joined"` is trusted. If several rows match a single object, pages miss models and `stream_find()` repeats
  them, as with `lazy="joined"`.

An eager mapping is still named in the query, because SQLAlchemy ignores it when it leads back to a model
already in the path: a `parent` of the same class, or the `books` of a book's author.

A single object that has the foreign key, `uselist=False`, is not joined, because several rows can match
it, such as the latest order of a customer. The join would repeat the customer, and push others out of
the page. A real one-to-one relationship read from that side costs one more query, unless the model says
`"joined"`.

Without either, the choice is a best effort: the repository sees which side has the foreign
key, not how many rows match or how large they are. The documentation recommends defining eager loading
in the relationship, and `load` for what only some callers need, with `"bind_manager.load_strategy"` where the best
effort isn't the best choice.

`"immediate"` is not kept, because it takes an object already in the session as it is: for
`"author.publisher"`, it would skip the publisher with no error.

So `"author.awards"` joins the author, then selects the awards of all the authors with one more query.

- A name that is not a relationship of the model, including a column, raises `UnmappedPropertyError`,
  before any query runs. In `stream_find()`, it raises when the iteration starts.
- `get()` always runs a `SELECT` by primary key, with or without `load`. `session.get()` would return a
  model that is already loaded without a query, but it ignores the options, doesn't flush pending changes,
  and returns models deleted in the session. With the `SELECT`, `get()` behaves as the other methods, and
  costs one more query when the model is already loaded. The `SELECT` loads what is missing on that model,
  and keeps its unsaved changes. The identifiers are those `session.get()` accepts, composite keys included.
- A relationship that is already loaded is not refreshed.
- `cursor_paginated_find()` finds the page in a subquery, then selects the models by joining it on every
  primary key column, in the order of the page. Selecting an alias of the model, as before, drops
  the loader options with no error. The change is in `_cursor_paginated_query()`, so custom methods can
  add options to its result too.
- Counts ignore `load`. Pages keep their size, because collections are never joined unless the mapping
  or `"bind_manager.load_strategy"` asks for it, and then the page is limited in a subquery.
- Every read that runs a query, except the streaming ones, calls `unique()` on the result. Without it, a
  model with a collection mapped as `lazy="joined"` can't be read at all by `get_many()`, `find()` and
  the paginated methods, with or without `load`.
- `stream_find()` still refuses collections mapped as `lazy="joined"`, or joined by
  `"bind_manager.load_strategy"`. Everything `load` chooses by
  itself can be streamed.

Out of scope, for a [custom method](#extending-the-repository) with the loader options it needs: another
strategy for one query, filtered collections, a subset of the columns, and relationships that only a
subclass of the model has.

/// details | Why names, and not SQLAlchemy options?
    type: tip

| Alternative | Why not |
|---|---|
| `options=[selectinload(BookModel.author)]` | The most flexible, but every caller has to know SQLAlchemy and the kind of each relationship, and its types enter the interfaces. Replacing the repository means changing its callers |
| Named sets declared on the repository, `load="detail"` | Every model that needs loading needs a subclass, and a custom method does the same |
| Custom methods only | Each one builds again the query of `get()`, `find()` or a paginated method |

The cost is that type checkers can't find a wrong name, only the error at runtime can.
///

/// details | Why not one strategy for every relationship?
    type: tip

Measured on SQLAlchemy 2.0.49 with 50 books, 10 tags and 10 reviews each. The rows are those of the
main query:

| Load | `joinedload()` | `selectinload()` |
|---|---|---|
| `author` | 1 query, 50 rows | 2 queries, 50 rows |
| `author.publisher` | 1 query, 50 rows | 3 queries, 50 rows |
| `tags` | 1 query, 500 rows | 2 queries, 50 rows |
| `tags` and `reviews` | 1 query, 5000 rows | 3 queries, 50 rows |

Joining an object the model has a foreign key to saves a query and adds no rows. Joining collections multiplies the rows, and
can't be streamed. A join is worse for a large object shared by many rows, because its columns are sent
again with each one: set `"bind_manager.load_strategy"` to `"selectin"` there.
///

#### Composite primary keys

`get()` accepts composite keys, so `get_many()` accepts the same identifiers: a value, a tuple in the order
of the key, or a dictionary by attribute name. Both read them with the same function, so a malformed
one raises the same `InvalidRequestError`, before any query runs.

| Key | Condition of `get_many()` |
|---|---|
| One column | `id IN (1, 2)` |
| Composite | `(a, b) IN ((1, 2), (3, 4))`, built with `tuple_()` |
| Composite, with a `None` in the identifier, or with a type that has a `bind_expression()` | `a = 1 AND b IS NULL`, joined to the others with `OR` |

A `NULL` never matches inside an `IN`, so identifiers that contain a `None` need a condition of their own.
The primary key of a normal table never has one. They are for models mapped to a view, a query or an outer
join, where no constraint backs the key, and for SQLite, which allows a `NULL` in a primary key. SQLAlchemy doesn't apply the SQL function of a type to the values of a
tuple, so these types need it too. SQLite refuses about 1,000 of these conditions in a query. No identifiers
return no models.

Cursor pages have a problem with the same rows. They select the models by joining the page on the primary key,
and `NULL = NULL` is not true, so a row with a `NULL` in its key is missing from the page, with no error.
The nullable columns of the key are compared with `is_not_distinct_from()`, and the others still with
`=`, so the query of most models doesn't change. In a model mapped to a query or to an outer join, every column
counts as nullable, because these return a `NULL` also for columns that can't be `NULL` in their table. A row
whose key is all `NULL` is left out of the page, because SQLAlchemy has no model for it.

`get_model_pk_names()` is the only function that reads the key of a model. `_model_pk()` keeps returning
one name, because custom repositories use it as a string, and refuses composite keys.

Out of scope: splitting a long list of identifiers into several queries.

The queries are tested on SQLite, PostgreSQL and MySQL, on sync and async repositories, with and without
`load`. The rows with a `NULL` in the key are tested on SQLite, because PostgreSQL and MySQL refuse them in
the primary key of a table.

/// details | Why `tuple_()`, and not `OR`?
    type: tip

An `OR` of `AND` conditions also works on databases without row values, such as SQL Server, but it fails on
SQLite with a long list. Measured on SQLAlchemy 2.1.10, with an `(int, UUID)` key and 20,000 rows, the best of 3 runs:

| Database | Keys | `tuple_().in_()` | `OR` |
|---|---|---|---|
| SQLite 3.50 | 900 | 2.2 ms | 13.2 ms |
| SQLite 3.50 | 1100 | 2.7 ms | error: expression tree is too large |
| PostgreSQL 17 | 5000 | 122.8 ms | 203.4 ms |
| MySQL 8.4 | 5000 | 37.2 ms | 1690.5 ms |

With two keys, all three databases use the index of the primary key for `tuple_().in_()`. The cost is that `get_many()`
with a composite key doesn't work on databases without row values.
///

#### Cursor pages

`cursor_paginated_find()` accepts any `order_by`, and its cursors are strings
([#186](https://github.com/febus982/sqlalchemy-bind-manager/issues/186)). v0 used a `CursorReference`, one column and one value:
repeated values skipped rows with no error, and composite keys didn't fit.

```python
page = await active_uow.books.cursor_paginated_find(order_by=["created_at"])
end = page.page_info.end_cursor
page = await active_uow.books.cursor_paginated_find(order_by=["created_at"], cursor=end)
```

- The order is `order_by`, followed by the primary key columns it doesn't name, in the direction of its last column, so
  that an index on `(created_at, id)` can be read backwards. Every position is then unique.
- A cursor holds the values of the row in these columns, and a hash of the model name, `search_params` and the order. If the
  hash is not the one of the call, `InvalidCursorError` is raised before any query. The order and the filters always
  come from the call: a cursor can come from a client, who could otherwise sort by any column.
- Filters whose type has no text that is the same in every process are hashed by name only. A changed value is not
  noticed, but a valid cursor is never refused.
- The values come from the database, as columns of the query, and not from the models. A model already in the session
  keeps the value it was given, which can be rounded when stored: the cursor would mark another position.
- MySQL and MariaDB sort `ENUM` by position, but compare it as text, so `level > 'low'` would lose rows. There the cursor
  contains the position, read from the database, and the query compares it. `SET` has the same problem, and is refused.
- A cursor contains the text that the database stores for an enum, not the member. The repository converts it, because it
  knows the column: a codec would need the class of the enum, and its value is often not what is stored and sorted.
- The models of all the pages are only counted with `count_total=True`: in a large table the count is much slower than the
  page. Another page is found by reading one more row, not by the count.
- The database says on which side of the cursor each row is, with a second column in the query. Comparing the values in
  Python was wrong when the database compares text in another way, such as MySQL, which ignores the case.
- The codec that translates a position to a string is a class in `_cursor_codec`, with no instances.
  `StrictCursorCodec` is the default. `LooseCursorCodec` has no hash, to change the filters between pages, and the
  repository doesn't compute it (`uses_query_hash = False`). An application can write its own, to sign cursors or support
  other types.

The rows after `(1, 2)` are `a >= 1 AND (a > 1 OR a = 1 AND b > 2)`. The first condition is redundant, but without it SQLite
and PostgreSQL read the index from its start.

`NULL` is sorted as the database does, as in `find()`: the lowest value on SQLite, MySQL, MariaDB and SQL Server, the highest on
PostgreSQL and Oracle. The conditions follow the dialect. On an unknown one, the query sorts `NULL` last itself, which can't use an index.

/// details | Why not another design?
    type: tip

| Alternative | Why not |
|---|---|
| The order in the cursor, instead of a hash | It reveals the names of the columns, and doesn't notice changed filters |
| Only the values, for every repository | Changing the sorting returns wrong pages with no error |
| A hash of the SQL | A new column in the model, or a new version of SQLAlchemy, would refuse the cursors clients hold |
| `(a, b) > (1, 2)` | MySQL reads the index from its start, and it can't mix directions |
| `NULL` always last | The database has to sort the rows on every page |
| `level IN (<the next values>)` for `ENUM` on MySQL | Faster, but the order would come from the model: if the column has another one, such as after a migration, rows are lost with no error |
| Refusing nullable columns | In models mapped to a view, every column can be `NULL` |
///

/// details | How fast are the pages?
    type: tip

Median time of a page of 50 models, with its previous row, far from both ends of 200,000 rows with an index on the ordering
columns. The slowest of a page forwards and one backwards, on local containers:

| Order | SQLite | PostgreSQL 17 | MySQL 8.4 |
|---|---|---|---|
| A column that can't be `NULL` | 0.2 ms | 2.6 ms | 5.7 ms |
| Two columns in different directions | 0.2 ms | 1.5 ms | 91 ms |
| A nullable column | 87 ms | 8.4 ms | 9.5 ms |

Only the first row, and the second on SQLite and PostgreSQL, don't depend on the size of the table. The slow part is finding the
row on the other side of the cursor: SQLite sorts all the rows before it when they can be `NULL`, and MySQL doesn't stop at the first
one with mixed directions. Splitting the query in two avoids it for `NULL`, and was left out because the SQL is more complex: the
documentation recommends columns that can't be `NULL`.
///

#### Repositories built with a bind

A repository can be built with `bind=` instead of a unit of work, when each call is a complete
operation on its own:

```python
books = SQLAlchemyAsyncRepository(model_class=BookModel, bind=sa_manager.get_async_bind())

book = await books.get(1)       # a transaction, committed
book.title = "New title"
await books.save(book)          # another transaction, committed
```

The repository creates a unit of work of its own, and each call of a public method runs in a
transaction of it: committed when the method returns, rolled back if it raises. Reads commit too:
with no writes, a commit and a rollback leave the database the same. The method runs on a copy of
the repository bound to that transaction, so the calls it makes on `self` join it. Custom methods
are therefore atomic without doing anything, see
[Extending the repository](#extending-the-repository). The methods are the same code in both modes,
so `save()` flushes in both, and only the moment of the commit differs.

Read-only transactions are a capability of the unit of work: `transaction(read_only=True)` rolls
back at the end and refuses writes, for every repository used in the block. A repository built
with a bind always commits, and a custom method that writes inside a read method is the
repository author's responsibility.

- Two calls are two transactions, with two snapshots: if the second fails, the first stays
  committed, and they may see different data. Use a unit of work when the calls must succeed or
  fail together, or a custom method that makes both calls, see
  [Extending the repository](#extending-the-repository).
- Returned models are detached. Their loaded attributes stay readable, because binds default to
  `expire_on_commit=False`; lazy relationships that were never loaded raise.
- Calling it inside a transaction of a unit of work opens a second, independent transaction:
  its own unit of work is not the one whose transaction is active, so the nesting guard can't
  see it. Inside a transaction, use the repositories of `active_uow`.
- Each call returns its connection to the pool when it ends, also when it fails or its task is
  cancelled.
- Passing both `uow` and `bind`, or neither, raises `InvalidConfigError`. A bind of the wrong kind
  raises `UnsupportedBindError`. `session=` is still refused.

## Transaction semantics

### Who opens the transaction

A repository never decides alone what a transaction contains. There are two ways to run one:

| | Unit of work | Repository built with a bind |
|---|---|---|
| Code | `async with uow.transaction() as active_uow:` then `active_uow.books.save(...)` | `BookRepository(bind=bind).save(...)` |
| A transaction is | the block | each call of a public method, including the calls it makes on `self` |
| Opened and committed by | the unit of work | a unit of work the repository creates |
| Several repositories in one transaction | yes | no |
| `after_commit()`, `savepoint()`, `active_uow.use_session()` | yes | no |
| Read-only | `transaction(read_only=True)` | no: every call commits |

Both end the same way: the semantics below, from the commit to closing the session and returning
its connection, are those of `transaction()`, which the repository calls.

Prefer the unit of work when an operation spans several calls or several repositories. A repository
built with a bind suits code where each call is a complete operation, such as scripts or simple
endpoints. See [Repositories built with a bind](#repositories-built-with-a-bind).

### A clean exit commits

| Exit | Database | Hooks |
|---|---|---|
| clean exit | `COMMIT` | run, in registration order |
| clean exit, `read_only=True` | `ROLLBACK` | none can be registered |
| clean exit, `read_only=True`, with unflushed changes | `ROLLBACK`, `ReadOnlyTransactionError` | none can be registered |
| exception in the block | `ROLLBACK`, exception propagates | do not run |
| `COMMIT` fails | `ROLLBACK`, exception propagates | do not run |
| clean exit while another task or thread is using the transaction | `ROLLBACK` when that operation ends, `ConcurrentSessionError` at once | do not run |

The session is closed in every case, before any hook runs. The exception is a block that ends, cleanly
or not, while another task or thread is using the transaction: there, the operation still running
closes the session when it ends. See [Concurrency](#concurrency).

/// details | Roll back with `session.close()`, not `session.rollback()`
    type: tip

Closing the session rolls back the database transaction and leaves loaded models readable.
`session.rollback()` also expires every model, whatever `expire_on_commit` says, so reading
`book.title` after a read-only block would raise `DetachedInstanceError`.

The exception is a failed flush, in the block or at the start of the commit: SQLAlchemy then rolls
back by itself and expires the loaded models, also with `expire_on_commit=False`. When the flush
succeeds and the database refuses the `COMMIT`, such as for a deferred constraint, they stay readable.
///

There is no attempt to guess whether anything was written. A block that only reads, and does
not say so, ends with a `COMMIT` that has nothing in it. See
[Why not commit only when something was written?](#design-decisions)

### Read-only transactions

```python
async with uow.transaction(read_only=True) as active_uow:
    book = await active_uow.books.get(1)
```

`read_only=True` replaces the final commit with a rollback. Nothing persists, whatever ran
inside the block. Models loaded inside it stay readable afterwards.

The unit of work owns the commit and the rollback, so code in any block must not call
`commit()` or `rollback()` on the session yielded by `use_session()`. In a read-only block, such a commit would persist
textual SQL.

So that a mistaken write is an error rather than a silent rollback, these raise
`ReadOnlyTransactionError`:

- a flush with pending changes, which covers every repository write (`before_flush`)
- `session.execute()` with an `insert()`, `update()` or `delete()` (`do_orm_execute`)
- leaving the block with changes that were never flushed, such as a modified model
- registering an `after_commit()` hook, since there will be no commit

Textual SQL, `session.connection()` and the `bulk_*` methods do not trigger those events.
They are rolled back without an error.

/// tip | This is not a database-level guarantee

No dialect option such as `SET TRANSACTION READ ONLY` is issued. If the database itself must
refuse writes, configure a second bind that points at a read-only role or a replica, and create
a second unit of work from the same class: `AppUnitOfWork([replica])`.
///

### After-commit hooks

A hook lets code deep in the domain register a side effect without opening the transaction
itself, and without every caller having to pass events back up:

```python
class OrdersUnitOfWork(Protocol):
    @property
    def orders(self) -> SQLAlchemyAsyncRepositoryInterface[OrderModel]: ...
    def after_commit(self, hook: Callable[[], Awaitable[None] | None]) -> None: ...

# domain service, possibly several calls below the use case that opened the transaction
async def place_order(active_uow: OrdersUnitOfWork, order: OrderModel) -> None:
    await active_uow.orders.save(order)
    active_uow.after_commit(lambda: publisher.order_created(order.order_id))
```

- Hooks run only after a successful commit, sequentially, in registration order.
- The transaction is finished by then. A hook that needs the database opens a new one.
- If a hook fails, `AfterCommitHookError` is raised with the original as `__cause__`, and the
  remaining hooks do not run. It tells "committed, but a side effect failed" apart from "the
  transaction failed". **Do not retry the transaction on this error.**
- Hooks registered inside a `savepoint()` that rolls back are discarded with it.
- Cancellation and other `BaseException`s propagate unchanged, and the remaining hooks do not
  run.

/// warning | Hooks are not durable

If the process dies between the commit and the hook, the side effect is lost. When that is not
acceptable, use a transactional outbox: declare the outbox table as an ordinary slot, and save
the event in the same transaction as the data.

```python
class AppUnitOfWork(AsyncUnitOfWork):
    orders = async_repository(OrderRepository)
    outbox = async_repository(OutboxMessage)
```

The relay that reads and publishes those rows is outside the scope of this library.
///

/// details | Why not SQLAlchemy's `after_commit` event?
    type: tip

Hooks are a plain list on the active unit of work, run by `transaction()` once the session is
committed and closed. SQLAlchemy's event listeners are synchronous, so they cannot await a
publisher, and they run while the session is still completing its commit, when it cannot emit
SQL.
///

### One call, one transaction

Every `uow.transaction()` call opens a separate session and a separate transaction. Opening one
inside another is refused with `TransactionAlreadyActiveError`, whether it is called on `active_uow` or
on the shared `uow`:

```python
async with uow.transaction() as active_uow:
    await some_service()        # calls uow.transaction() inside: TransactionAlreadyActiveError
```

Without this, the inner writes would commit separately, and could block on locks held by the outer
transaction.

Three rules follow:

- **Boundaries belong to entry points by default**, meaning use cases, CLI commands and worker
  handlers, and a service receives `active_uow`. Transactions hold a connection, so keep them short. The
  design can move a boundary into a service when the requirements call for it, as long as the
  service is never called inside another transaction of the same unit of work.
- **An independent transaction means a second unit of work instance.** For example, an audit row
  that must survive a rollback. The guard is per instance, so `AppUnitOfWork([bind])` created for
  that purpose is allowed, and makes the intent visible.
- **Partial rollback means `savepoint()`.**

```python
async with uow.transaction() as active_uow:
    await active_uow.orders.save(order)

    try:
        async with active_uow.savepoint():
            await active_uow.audit.save(entry)      # can fail without losing the order
    except IntegrityError:
        logger.warning("audit entry skipped")
```

Catch the exception outside the `savepoint()` block. If a failed flush is swallowed inside it,
the exit of the block raises `PendingRollbackError`.

The outer transaction stays usable after a failed savepoint, with three exceptions. Entering the
block flushes the changes already pending: if that flush fails, the outer transaction is lost,
even when the error is caught outside the block. Cancelling a task, or a timeout, while a
statement is running invalidates the connection: the outer block raises `PendingRollbackError`
when it exits, its rows are lost and its hooks do not run. Cancelling between statements is safe.
The last one is a savepoint that ends while another task or thread is using the transaction, see
[Concurrency](#concurrency).

A model changed inside a savepoint that rolls back is expired. Reading it in async code raises
`MissingGreenlet`. A model not changed inside the savepoint stays readable.

/// warning | SQLite with `pysqlite` and `aiosqlite`

By default these drivers do not send `BEGIN` until the first write. A savepoint opened before any
write therefore survives a rollback of the outer transaction, and a textual `INSERT` in it
persists even after a `read_only=True` block. Write first, or see
[SQLAlchemy's notes on SQLite transactions](https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#sqlite-transactions).
///

/// details | How nesting is detected, and what is not caught
    type: tip

The unit of work keeps a marker in a `ContextVar`: an identifier of the unit of work, and the task
or thread that opened the transaction. `transaction()` refuses when the marker is active and has
the same owner. The marker is only used to refuse, never to find a session, so a missed case
opens an independent transaction rather than using the wrong session.

On exit, make the marker inactive instead of relying on a `ContextVar` reset token. A framework
can run the exit in a different context, where resetting the token fails.

These cases are not caught:

- **A child task or another thread**, when the block is still open. A background job may open its
  own transaction legitimately, and cannot be told apart from a mistake. This includes
  `asyncio.gather()` and, on Python 3.11, `asyncio.wait_for()`, which run coroutines in new tasks.
- **A handler whose transaction was opened by a sync FastAPI `yield` dependency**, because the
  handler runs in a different context.
- **A nested one-liner**, `AppUnitOfWork([bind]).transaction()`, because it is a new instance.

Passing `active_uow` down to services, rather than importing `uow`, avoids all of them.
///

/// details | Why savepoints are not optional sugar
    type: tip

A savepoint is a marker inside an open transaction. You can undo back to it without
destroying the whole transaction:

```sql
BEGIN;
  INSERT INTO orders ...;        -- (1)
  SAVEPOINT sp1;
    INSERT INTO audit_log ...;   -- (2)
  ROLLBACK TO SAVEPOINT sp1;     -- undoes (2), keeps (1)
COMMIT;
```

Once a `flush()` fails, SQLAlchemy refuses further work until something rolls back. Catching
the exception of a failed `save()` without a savepoint therefore does not rescue the
transaction: the exit tries to commit, raises `PendingRollbackError`, and no hook runs.
///

### Concurrency

A session cannot serve two operations at once, and SQLAlchemy does not reliably detect it.
The active unit of work marks itself as busy while a repository method runs, and raises
`ConcurrentSessionError` if a second asyncio task, or a second thread, starts another:

```python
async with uow.transaction() as active_uow:
    await asyncio.gather(active_uow.books.get(1), active_uow.books.get(2))   # ConcurrentSessionError
```

Concurrent calls to `uow.transaction()` from different tasks or threads are fine, because each has
its own session.

Sequential use from a child task is fine, and a repository method calling another is
re-entrant. The guard applies to the sync unit of work too, because an explicit object can be
handed to a `ThreadPoolExecutor` worker.

/// details | Why a transaction can't run two queries at once
    type: tip

A transaction runs on one database connection, and a connection runs one statement at a time.
Queries that must run in parallel need several connections, so several transactions.

SQLAlchemy only partly detects concurrent use of a session. Measured with `gather()` of three
queries on one `AsyncSession`, with aiosqlite, and with asyncpg and psycopg on PostgreSQL:

| The session | SQLAlchemy 2.0.49 |
|---|---|
| has not acquired its connection yet | raises `InvalidRequestError` ("provisioning a new connection"), and the session is left broken: closing it raises `IllegalStateChangeError`, and the connection is not returned to the pool |
| already has its connection | raises nothing: the statements are queued one after another, three `pg_sleep(0.3)` take 0.9 seconds |

So the guard costs no parallelism, which a transaction never had. It replaces the broken
session with a `ConcurrentSessionError` raised before the session is touched, so the transaction
stays usable, and it refuses the silent case, where tasks would take turns on the same ORM state:
one task's autoflush could write the half-finished changes of another.
///

What the guard covers, inside a transaction:

| Code | Result |
|---|---|
| `await active_uow.books.get(1)`, then `await active_uow.books.get(2)`, in any tasks | runs |
| `asyncio.gather(active_uow.books.get(1), active_uow.books.get(2))` | `ConcurrentSessionError`. `gather()` doesn't cancel the first call: it runs to its end, then closes the session and returns the connection. A `TaskGroup` cancels it instead |
| `gather()` of repository calls inside a custom method's `_use_session()` block | `ConcurrentSessionError`: `gather()` runs each call in a child task, another owner |
| `gather()` of `session.execute()` calls, with the session of one `use_session()` block | `ConcurrentSessionError` |
| a lazy load, `book.tags` or `await book.awaitable_attrs.tags`, while another task or thread uses the transaction | `ConcurrentSessionError` |
| `gather()` of a lazy load and any other operation | `ConcurrentSessionError` for the second one |
| a lazy load inside the same task's own operation, or between the lists of `stream_find()` | runs |

To run queries in parallel, give each task its own transaction:

```python
async def load(book_id: int) -> BookModel:
    async with uow.transaction(read_only=True) as active_uow:
        return await active_uow.books.get(book_id)

books = await asyncio.gather(load(1), load(2))     # two sessions, two connections
```

A repository built with a bind already works this way: `gather(books.get(1), books.get(2))` runs
each call in its own transaction. Inside a custom method, `self` is bound to the method's
transaction, so calls gathered there are refused like in a unit of work.

The same mark is checked when the block exits. If a repository method is still running in a child
task or another thread, the block raises `ConcurrentSessionError` at once. Committing there would
succeed silently, with no certainty about what was included. If the block is already failing, its
own exception propagates instead, for example when one of several `gather()` calls fails. An
operation held by the task that leaves the block, such as a suspended generator, is not concurrent
use, and the block commits.

The block never waits, and it never touches a session that is in use. The operation still running
closes the session when it ends, and closing rolls back. Until then the transaction keeps its
connection and its locks, but nothing can commit it. Any new operation raises
`NoActiveTransactionError`. If an operation ends after its block, it does not raise an error because
of that.

/// details | Why the block does not close the session itself
    type: tip

Database drivers do not support closing a connection while a statement is running on it. Some
raise an error, and `sqlite3` used from two threads can crash the interpreter. Waiting for the
operation is not safe either, because a stuck task would block the exit forever.
///

The session is closed for good after every block, so an operation left running cannot open a new
transaction and leak a connection. This needs SQLAlchemy 2.0.22 or later, below the minimum
version of v1. If closing the session fails while an exception is already propagating, the error
is added to that exception as a note, so it never replaces it. Without one, the error propagates.

The guard covers each `use_session()` block, and each statement executed by the session. A
`do_orm_execute` listener, registered on the session of each transaction, handles the statements that
don't go through `use_session()`, such as lazy loads:

| Who uses the transaction | The statement |
|---|---|
| nobody | runs as an operation of its own |
| the same task or thread | runs, as part of the operation in progress |
| the block that just ended, flushing before its commit | runs: a flush can lazy load too |
| another task or thread | `ConcurrentSessionError` |
| nobody, because the transaction is over | `NoActiveTransactionError`, or SQLAlchemy's `InvalidRequestError` in the task or thread that ended the block |

A lazy load reads all its rows before its operation ends. If the block ended meanwhile, that operation
closes the session, and rows not read yet would be lost. Other statements keep their result as it is,
because it may be streamed.

Work on a session that executes no statement through it stays outside the guard: `flush()`,
`connection()` and the `bulk_*` methods. So does reading a result after `execute()` returned. Code that holds
the session yielded by `use_session()`, or by a repository's `self._use_session()`, must not share it
between tasks.

Starting and ending a `savepoint()` are guarded like two short operations. The code inside the block is
not, so child tasks can use the transaction there, one at a time. If another task or thread is running
an operation:

| Moment | Result |
|---|---|
| the savepoint starts | `ConcurrentSessionError`, and the transaction stays usable |
| the savepoint ends cleanly | `ConcurrentSessionError`, and the whole transaction is over |
| the savepoint block raises | its own exception, and the whole transaction is over |

The whole transaction is over because the savepoint cannot be rolled back while its connection is in
use. Going on could commit the changes it should undo. Catching the exception does not change this:

- `active_uow` raises `NoActiveTransactionError` from then on.
- The enclosing savepoints and the transaction block raise `ConcurrentSessionError` when they end,
  even if the other operation has finished. If they are already failing, their own exception
  propagates.
- No hook runs, and the last operation to end closes the session.

Wait for child tasks before leaving the transaction block: a savepoint they still have open is
committed with it, if no operation is running. Leaving that savepoint cleanly afterwards raises
`NoActiveTransactionError`. If its block raises, its own exception propagates, but the changes are
already committed.

## New exceptions

| Exception | Raised when |
|---|---|
| `NoActiveTransactionError` | a session, hook, savepoint or repository is used without an active transaction |
| `TransactionAlreadyActiveError` | `transaction()` is called inside another transaction of the same unit of work |
| `ConcurrentSessionError` | two tasks or threads operate on one transaction simultaneously, or a transaction or savepoint block exits while another task or thread still runs an operation |
| `ReadOnlyTransactionError` | a write or a hook registration is detected in a read-only transaction |
| `AfterCommitHookError` | a hook failed after a successful commit |

## Using it

### Recommended structure

Infrastructure declares one concrete unit of work:

```python
class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)
    orders = async_repository(OrderRepository)
```

The dependency injection container provides it, and is the only place that knows about binds.
With `dependency-injector`, for example:

```python
class Container(DeclarativeContainer):
    bind_manager = Singleton(
        SQLAlchemyBindManager,
        config=...,
        metadata=Object(Base.metadata),
    )
    unit_of_work = Singleton(
        AppUnitOfWork,
        binds=List(bind_manager.provided.get_async_bind.call()),
    )
    create_order = Factory(CreateOrder, uow=unit_of_work)
```

A container is not required. A module-level `uow = AppUnitOfWork([bind])` works the same way.

The domain declares the slice it needs:

```python
class BooksUnitOfWork(Protocol):
    @property
    def books(self) -> SQLAlchemyAsyncRepositoryInterface[BookModel]: ...

async def reserve_book(active_uow: BooksUnitOfWork, book_id: int) -> BookModel: ...
```

`AppUnitOfWork` satisfies every such slice structurally. To keep the library out of the
domain completely, type the member with your own repository protocol.

/// warning | Declare protocol members as `@property`

A plain attribute in a protocol means "settable". A slot is read-only, so it does not satisfy
`books: SQLAlchemyAsyncRepositoryInterface[BookModel]`, and mypy rejects it.
///

In this structure, the application layer opens the transaction:

```python
class CreateOrder:
    def __init__(self, uow: AppUnitOfWork) -> None:
        self._uow = uow

    async def __call__(self, book_id: int) -> OrderDTO:
        quote = await pricing.get_quote(book_id)        # slow I/O, no transaction open

        async with self._uow.transaction() as active_uow:
            await reserve_book(active_uow, book_id)
            order = await active_uow.orders.save(OrderModel(book_id=book_id, price=quote))
            active_uow.after_commit(lambda: publisher.order_created(order.order_id))

        return OrderDTO.from_model(order)
```

Both `order.order_id` in the hook and `OrderDTO.from_model(order)` read the model after the commit, when
the session is already closed. This works because binds default to `expire_on_commit=False`.

A domain service can also receive the unit of work and open its own transactions, through a protocol for
`transaction()`. [Depend on the repositories you use](../repository/dependency_injection.md) shows both
structures.

/// note | Applications can choose `expire_on_commit=True`

The unit of work respects the `session_options` of the bind, and does not enforce a value. With `True`,
SQLAlchemy expires the models when it commits, and they can't be loaded again because the session is closed:

| Reading a model | `False` (default) | `True` |
|---|---|---|
| inside the block | works | works |
| in an `after_commit()` hook | works | `DetachedInstanceError` |
| after the block | works | `DetachedInstanceError` |
| after a `read_only=True` block | works | works, because nothing is committed |

`True` prevents models from being used outside their transaction. The application then reads what it needs
inside the block, for example `order_id = order.order_id` before registering the hook.
///

/// note | Columns computed by the database on update

After an `UPDATE`, SQLAlchemy does not read back a column with a server-side `onupdate`, such as
`onupdate=func.now()`. Reading it raises `MissingGreenlet` inside an async block, and
`DetachedInstanceError` after any block. Set `__mapper_args__ = {"eager_defaults": True}` on the model
to load the value during the flush.
///

### Synchronous applications

```python
class AppUnitOfWork(UnitOfWork):
    users = repository(UserModel)

uow = AppUnitOfWork([sa_manager.get_sync_bind()])

with uow.transaction() as active_uow:
    active_uow.users.save(UserModel(name="Federico"))
```

### Request-scoped transactions

One transaction per HTTP request is possible, but is not the recommended default. It holds a
connection for the whole request, including any slow I/O.

```python
async def request_transaction() -> AsyncIterator[AppUnitOfWork]:
    async with uow.transaction() as active_uow:
        yield active_uow
```

/// warning | Check when your framework commits

In FastAPI, depending on the version and the dependency's scope, the code after `yield` can
run after the response was sent. A failed commit is then too late to change the response.

Do not use `@app.middleware("http")` for the boundary: a handler exception may already have
been converted to a 500 response, so the block exits cleanly and commits a failed request.
///

### Testing

`sqlalchemy_bind_manager.testing` ships `FakeUnitOfWork`, to test
application code without a database and without patching. The runtime package never imports it.

```python
from sqlalchemy_bind_manager.testing import FakeUnitOfWork

fake = FakeUnitOfWork(AppUnitOfWork)
fake.repos.books.get.return_value = BookModel(book_id=1)

await CreateOrder(fake.uow)(book_id=1)

fake.repos.orders.save.assert_awaited_once()
assert fake.commits == 1
```

| Member | Purpose |
|---|---|
| `fake.uow` | the object to inject, statically typed as `AppUnitOfWork` |
| `fake.repos.books` | the stand-in for the `books` slot; `fake.repos` is typed as `Any` so that mock attributes type check |
| `fake.commits`, `fake.rollbacks` | how many transactions ended each way, a read-only exit being a rollback |

- **Repositories are mocked automatically**, with `create_autospec` on the class each slot declares.
  Custom and async methods work, while a misspelled method or a wrong call signature raises.
- **Return values are set by the test**, `save()` and `save_many()` included. Their real
  implementations can populate primary keys and column defaults, so a default that returns the
  argument unchanged would mislead.
- **A stand-in can be supplied by slot name**: `FakeUnitOfWork(AppUnitOfWork, books=my_fake)`.
  This is required for a `RepositorySlot` with a custom factory, because its class is not known. Using
  such a slot without one raises an error that says so.
- **An unknown slot name raises immediately**: `ValueError` in the constructor, `AttributeError` from `fake.repos`.
- **Stand-ins are shared by all the transactions of one fake**, so they can be inspected after the block.

`fake.uow` is an instance of a generated subclass of `AppUnitOfWork`, with its slots replaced and no
database session. It runs the real `transaction()`, `savepoint()` and `after_commit()` code, so hooks,
exits, nesting and active-state errors are not reimplemented. The class's `__init__` is not called, so
no bind is needed, and attributes set by a custom `__init__` are missing.

/// warning | What the fake cannot tell you

Anything that depends on a real session is not reproduced: constraints, generated keys, queries,
detection of writes in a read-only transaction, and the concurrency guard inside repository methods.
`active_uow.use_session()` raises an error in a fake. Test that code with the real unit of work and a test database.
///

Code that receives a repository, such as one built with a bind, needs no unit of work:
`create_autospec(BookRepository, instance=True)` builds the same mock the fakes use for a slot. A fake bind would not
help, because a repository built with a bind creates a unit of work of its own, which requires a real one.

Domain code needs even less: a dataclass holding the repository mocks satisfies a protocol
slice. Test repositories themselves against a real database, with a unit of work subclass
that declares only the repository under test.

## Extending the repository

Subclassing the repository to add custom methods is a supported use case, but until now the
API those methods need was never documented. V1 defines that contract:

```python
class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel

    async def find_active(self) -> list[OrderModel]:
        stmt = self._find_query({"status": "active"})
        async with self._use_session() as session:
            return list((await session.execute(stmt)).scalars())

    async def archive(self, instance: OrderModel) -> None:
        self._fail_if_invalid_models([instance])
        instance.status = "archived"
        async with self._use_session() as session:
            await session.flush()
```

| Member | Purpose |
|---|---|
| `self._use_session()` | context manager that lends the session of the transaction for one operation, from the unit of work's `use_session()`, under the concurrency guard |
| `self._model` | the mapped class |
| `self._max_query_limit` | pagination ceiling, overridable |
| `self._find_query(search_params, order_by)` | build a filtered `Select` |
| `self._paginate_query_by_page(stmt, items_per_page, page)` | offset pagination |
| `self._cursor_paginated_query(...)` | cursor pagination |
| `self._count_query(stmt)` | wrap a query in a count |
| `self._model_pk()` | primary key attribute name, which can differ from the column name |
| `self._fail_if_invalid_models(instances)` | reject models from another repository |

Everything else is internal and may change without notice. A subclass that overrides
`__init__` must accept the active unit of work as the `uow` keyword and pass it on with
`super().__init__(uow=uow)` before it can be used in a slot, which builds the repository with
`uow=`.

A custom method can call the repository's other methods on `self`, and they share one transaction,
whichever way the repository was built:

```python
class BookRepository(SQLAlchemyAsyncRepository[BookModel]):
    _model = BookModel

    async def rename(self, book_id: int, title: str) -> BookModel:
        book = await self.get(book_id)
        book.title = title
        return await self.save(book)
```

With a unit of work, the calls run in the caller's transaction. With a bind, the public methods of
the class are wrapped when it is defined: each call runs in a transaction of the repository's own
unit of work, on a copy of the repository bound to it, so `self` inside the method is that copy.
`rename()` commits once, or rolls back both calls if one fails. Calling it inside another public
method joins the outer one: it runs on the bound copy, which doesn't open transactions.

- Every public method of an async repository must be async: a coroutine or an async generator
  function. A sync one would have to become a coroutine to run in an async transaction, which would
  change what it returns, so defining it raises a `TypeError` that names the method.
- Every public method of a sync repository must be sync: a plain function or a generator. An async
  one would block the event loop on every query, and an async application should extend
  `SQLAlchemyAsyncRepository` instead. Defining it raises a `TypeError` too. A sync repository used
  from async code runs in a worker thread, through `asyncio.to_thread()`, where its methods are sync.
- Protected methods, whose names start with `_`, are not wrapped and can be of either kind, such as a
  sync helper that builds a query in an async repository.
- Methods inherited from mixins are wrapped too, on the class that inherits them.
- Generator methods use a new unit of work for each call instead of the repository's own, so that
  a stream paused between results doesn't block the repository's other calls.
- A public method called from outside inside one of `self._use_session()`'s blocks raises
  `TransactionAlreadyActiveError`, as in a unit of work. To group calls outside a public method, use
  a unit of work, or write another public method.

/// details | Why wrap the public methods, and not a reentrant `_use_session()` or explicit blocks
    type: tip

- A `_use_session()` that joins the block it is nested in, like v0's scoped session, needs to know
  that a block is open. Kept in a `ContextVar`, it leaks from generators: a generator runs in its
  caller's context, so while one is paused inside `_use_session()`, the caller's other calls join its
  transaction. Measured with a prototype, a save between the results of a read-only stream raised
  `ReadOnlyTransactionError`, and a save after a stream abandoned without `close()` was never
  committed, with no error. The wrapper writes nothing in the context: only the copy joins.
- An explicit context manager in each custom method, `async with self._atomic() as repo:`, yielding
  the bound copy, works too, and was the previous design. But every method must remember it and use
  `repo` instead of `self`, and forgetting it makes the method silently non-atomic with a bind.
- The wrapper is applied once, when the class is defined, not in `__getattribute__`, so attribute
  access costs nothing. Measured on SQLite, a `get()` takes 115 µs wrapped against 113 µs before.
///

### Methods that yield results

`stream_find()` reads a large table without loading it all in memory. It takes the filters and the
order of `find()`, runs one query, and yields its results as lists of `batch_size` models:

```python
async with uow.transaction(read_only=True) as active_uow:
    async for books in active_uow.books.stream_find({"genre": "sci-fi"}, order_by=["title"]):
        await search_index.add_many(books)      # or `for book in books:`
```

Custom methods stream a query of their own through the protected `_stream()`, which `stream_find()`
uses too:

```python
class LoanRepository(SQLAlchemyAsyncRepository[LoanModel]):
    _model = LoanModel

    async def stream_overdue(self) -> AsyncGenerator[list[LoanModel], None]:
        async for loans in self._stream(select(LoanModel).where(LoanModel.due < func.now())):
            yield loans
```

The signatures, where the sync ones are plain generators returning `Generator`:

```python
async def stream_find(
    self,
    search_params: Mapping[str, Any] | None = None,
    order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
    *,
    batch_size: int = 100,
    load: Iterable[str] | None = None,
) -> AsyncGenerator[list[MODEL], None]: ...

async def _stream(self, stmt: Select, *, batch_size: int = 100) -> AsyncGenerator[list[Any], None]: ...
```

- `_stream()` doesn't infer the type of the results, so custom methods annotate what they yield. The
  type of `select(BookModel)` is `Select[tuple[BookModel]]` in SQLAlchemy 2.0 and `Select[BookModel]`
  in 2.1, and no single annotation accepts both.

- Every list has `batch_size` items, except the last one, which can be shorter. No list is empty: a
  query with no results yields nothing.
- `_stream()` marks the transaction as in use only while it runs the query or fetches a batch, never
  while it yields. Between two lists, other operations and other tasks can use the transaction.
- They are annotated as generators, not iterators, because type checkers reject `closing()` and
  `aclosing()` on an iterator, which has no `close()`.
- `stream_find()` is added to both repository interfaces. In the async one it is declared with `def`,
  not `async def`, because calling an async generator returns the iterator without awaiting.
- With a unit of work, the stream runs in the caller's transaction. Fetching a batch after the block
  raises `NoActiveTransactionError`.
- With a bind, the stream holds one transaction, and one connection, until the loop ends. A caller
  that leaves the loop early uses `contextlib.aclosing()`, or `closing()` for the sync version, so that
  the connection is returned at once rather than when the generator is garbage-collected.
- A `batch_size` lower than 1 raises `ValueError`, when the iteration starts. Without the check, 0
  yields nothing, with no error.
- Eager loading that needs the whole result, `joinedload()` of a collection or `subqueryload()`, raises
  SQLAlchemy's `InvalidRequestError`. `selectinload()` works, one query per batch.
- With a bind, the streamed models belong to the stream's transaction until it ends. It stores their
  changes, and `save()` and `delete()`, which run in transactions of their own, refuse them. To change
  streamed models, use a unit of work.
- On MySQL and MariaDB, the client reads all the rows at once, and only the models are created in
  batches. Their drivers drop the unread rows of a server-side cursor when the connection runs another
  statement, so the stream would end early with no error, even when only `selectinload()` runs one.

Never `yield` inside `self._use_session()`. A generator pauses at each `yield`, so the transaction would stay
marked as in use while nothing is running. The next operation, or the end of the block, could then raise
a false `ConcurrentSessionError`. Nothing enforces this rule: `_stream()` is there so that custom
methods don't need to yield inside the block.

/// details | Why one streaming method, and not a streaming mode for every read?
    type: tip

Only `find()` has a result of unlimited size. A page has at most `_max_query_limit` models, 50 by
default, and the cursors in its metadata need the first and the last one. `get_many()` returns at most
one model per identifier, which the caller already holds.

| Alternative | Why not |
|---|---|
| A flag, `find(stream=True)` | With a bind, the transaction ends when `find()` returns, before the rows are read. It needs a special case in the wrapper and overloads in every class and interface, and async callers write `async for book in await repo.find(stream=True)` |
| A view with the same methods, `repo.streaming.find()` | To be typed, it declares every method again, and custom methods are written twice |
| A guard that ignores an owner that is a finished task or a dead thread | It doesn't help while the task that paused the generator is alive, and a generator that resumes could run unguarded |
| Yielding single models | Code that needs a whole batch, such as a bulk API call, has to group them again. Code that handles one model at a time only adds a `for` loop over the list |
///

/// details | When is pagination better than streaming?
    type: tip

Both keep one batch in memory. A stream runs one query, and all its results come from it. Pagination
runs two queries per page, and `paginated_find()` can skip or repeat models that others add or delete
in the meantime, depending on the isolation level.

A stream keeps its transaction and its connection until it ends. When each batch is slow to process,
or must be committed on its own, or the work must resume after a failure, use
`cursor_paginated_find()`, with a transaction for each page.
///

## Breaking changes

V1 has no compatibility layer and no deprecation period. Supporting both models would mean
keeping a session registry and two meanings of the same classes, which is what this redesign
removes.

| V0 | V1 |
|---|---|
| `sa_manager.get_bind()` | `sa_manager.get_sync_bind()` or `sa_manager.get_async_bind()` |
| `sa_manager.dispose_engines()` | `with sa_manager:` or `async with sa_manager:` |
| `bind.declarative_base` | the application's own `DeclarativeBase` class |
| `bind.registry_mapper`, `sa_manager.get_mapper()` | the application's own `registry()` |
| `bind.registry_mapper.metadata` | `bind.metadata`, passed to the manager with `metadata=...` |
| `Repository(bind)`, committing per operation | `Repository(bind=...)`, still committing per operation, or a slot on a unit of work, which commits on exit |
| `Repository(session=...)` | a slot on a unit of work |
| `UnitOfWork(bind)` | `UnitOfWork([bind])` |
| `with uow.transaction() as session:` | `with uow.transaction() as active_uow:`, with the session from `active_uow.use_session()` |
| `uow.transaction(read_only=True)` | same call, but it also raises on detected writes |
| `register_repository()` / `uow.repository(name)` | `repository()` / `async_repository()` slots |
| `with self._get_session(commit=False) as session:` in subclasses | `with self._use_session() as session:`: renamed, no `commit` parameter |
| `RepositoryNotFoundError` | removed, a missing slot is an `AttributeError` |
| `SessionHandler` / `AsyncSessionHandler` (private) | removed |

Old code must fail loudly rather than behave differently. In particular, constructing a
repository from a session raises `InvalidConfigError`, with a message that points to the
unit of work. A repository built with `bind=` keeps the V0 behaviour, one transaction per call,
so that code keeps working with the same meaning.

/// details | Implementation note
    type: tip

The new constructor has no `session` parameter, so Python alone would raise a generic
`TypeError`. Check for that keyword in `BaseRepository.__new__`, which runs before the constructor
signature is applied and also covers subclasses with their own `__init__`. mypy still checks calls
against `__init__`, so it reports the old keyword too.

Every parameter is keyword-only: `uow=`, `bind=` and `model_class=`. A call always says which kind
of repository it builds, and the name says what is expected: the object yielded by
`transaction()`, not the unit of work. Arguments passed by position raise a `TypeError`.
///

The [V0 to V1 migration guide](../migration-v1.md) is updated by every pull request that changes what
an application has to do to upgrade.

## Design decisions

/// details | Why does the application own the mapping?
    type: tip

Mapping a model changes the class itself, and SQLAlchemy allows it once per process. Engines and
sessions can be created and disposed many times. In V0 every manager created its own registry, so a
second manager in the same process, such as a restarted container or the next test, either failed to
map the models again or silently had no tables to give to Alembic.

| Alternative | Why not |
|---|---|
| An optional registry in the config, created by the manager if missing | It keeps two ways to declare models, and the default one still has the defect |
| A registry shared inside the package, by bind name | Renaming a bind loses the tables, and unrelated managers using the same name share them |
| A registry shared inside the package, by database URL | A mapping describes models, not a database: a replica or a test database gets an empty registry |
| Helpers on the manager that map a model only once | They hide conflicting mappings, and models depend on a manager again |

The metadata is an argument of the manager, and not a field of `SQLAlchemyConfig`, because the
configuration is often loaded from environment variables, which cannot contain Python objects.
///

/// details | Why keep `bind=` on repositories?
    type: tip

A repository used on its own, for example in a script or a simple CRUD endpoint, would otherwise
need a unit of work class and a `with` block around every call. V0 code built with a bind keeps
working, with the same meaning.

The reasons V0's bind mode was a problem don't apply to it:

- `save()` flushes in both modes, so the methods have one contract; only the moment of the commit
  differs.
- There is no session registry: each block gets a new session from its own `transaction()`, with
  the same commit, rollback and close handling.
- The mode is chosen by an explicit keyword, `uow=` or `bind=`, and a unit of work without an
  active transaction is still refused, so passing `uow` where `active_uow` was meant still fails.

| Alternative | Why not |
|---|---|
| Accept a bind as the first argument | The first argument would mean two things, and mypy could not tell a forgotten unit of work from an intended bind. Every parameter is keyword-only instead |
| A `standalone=True` slot on the unit of work | Declarative, but a slot used outside a block would stop raising `NoActiveTransactionError`, and V0 code would still need rewriting |
| A bind declared on the repository class | Binds are created at runtime, after the classes: it needs a global registry of managers |
///

/// details | Why not an ambient transaction scope?
    type: tip

The previous version of this design kept repositories as application-lifetime singletons that
looked up the current session through a `ContextVar`.

That hides the transaction from every signature: nothing tells you a function needs one until
it raises. It also makes a request-wide transaction the path of least resistance, which is
what this redesign moves away from. With an explicit object, the dependency is a typed
argument, and nothing has to be looked up.

Shipping both would recreate the "several ways to do it" problem described above.
///

/// details | Why `uow.transaction()` and not `with uow:`?
    type: tip

`with uow:` followed by `uow.books` cannot say which transaction it means once `uow` is shared.

Keeping the state on the object breaks as soon as two requests overlap, so the failure only shows
under load. Keeping it in a `ContextVar` brings the ambient model back, with two gaps: a task
started inside a block inherits the parent's transaction and cannot open its own, and a sync
FastAPI `yield` dependency opens a transaction that the handler cannot see.

An earlier draft made the unit of work single use instead, which forced every application to
inject a factory. A method that yields a fresh object needs neither, and follows SQLAlchemy's own
`with engine.begin() as conn:`.
///

/// details | Why does the unit of work take the binds, and not the repository?
    type: tip

The bind decides where the transaction opens, and the unit of work owns the transaction. With a
bind on each slot, two slots could disagree, and one block would need two transactions that
cannot commit atomically.

It also keeps the database out of the class. The same unit of work can run on the main database,
a replica or a test database, and the container can create binds at startup rather than at import
time.

For the same reason there is no check that a model belongs to the bind's metadata: it would
reject a replica configured without it. A model used with the wrong database normally fails on its first query,
because the table does not exist.
///

/// details | Why not commit only when something was written?
    type: tip

The previous version detected writes through session events plus the pending state at exit, and
rolled back when it found none. Measured on SQLAlchemy 2.0.49, that loses data silently:

| Inside the block | Detected as a write |
|---|---|
| `save()` with flush | yes |
| `session.execute(insert(...))` | yes |
| `session.execute(text("INSERT ..."))` | **no** |
| `session.connection().execute(insert(...))` | **no** |
| `session.bulk_save_objects()` / `bulk_insert_mappings()` | **no** |
| `save()` fails and the caller swallows the error | **no** |

The middle rows are what the `use_session()` escape hatch is for. The last one is worse: the block
would look successful and run its hooks, announcing a row that does not exist. Committing
makes it fail loudly with `PendingRollbackError`.

The cost of always committing is an empty `COMMIT` after a block that only reads, which
`read_only=True` avoids.
///

/// details | Why not keep `scoped_session` as the registry?
    type: tip

A registry exists to find a session that was not passed to you. Repositories now receive their
unit of work, so there is nothing to look up, no task or thread to key on, and no `remove()`
to forget.
///

/// details | Why must repositories always flush?
    type: tip

It makes the postcondition of `save()` identical in every context: the primary key is
populated when the call returns.

It also fixes error locality. Without a flush, an `IntegrityError` surfaces wherever the
transaction happens to commit, often far from the cause. With a flush, it raises at the
offending line.

The cost is a round trip per write, and SQL ordering within a transaction becomes visible to
the caller. That is the correct trade for a repository.
///

/// details | Why is the fake built from the application's class?
    type: tip

A standalone fake is not an `AppUnitOfWork`, so mypy rejects passing it to
`CreateOrder(uow: AppUnitOfWork)`. It would also need its own copy of the hook, savepoint and exit
behaviour, kept equal to the real one.

A public protocol for "something with a `transaction()` method" would fix the typing, but every use
case would then import a library type. An abstract base class has the same problem, and requires
inheritance as well. An application that wants this isolation can declare its own protocol, which
`AppUnitOfWork` satisfies without inheriting from it:

```python
TX = TypeVar("TX", covariant=True)

class Transactions(Protocol[TX]):
    def transaction(self, *, read_only: bool = False) -> AbstractAsyncContextManager[TX]: ...

class CreateOrder:
    def __init__(self, uow: Transactions[OrdersUnitOfWork]) -> None: ...
```

In-memory repositories are not provided either. They could not run custom queries or enforce
constraints, so a test could pass on behaviour the database rejects.
///

/// details | Why two slot functions?
    type: tip

A single function that infers sync or async from the owner class cannot be expressed in static
typing.
///

## Limitations

A unit of work covers exactly one bind, the same limitation as today. Writing to several
databases atomically takes two-phase commit, which is not planned: a crash between `PREPARE` and
`COMMIT` leaves locks held until something outside this library resolves them. When eventual
consistency is enough, use an outbox.

/// details | Could it be added later?
    type: tip

Yes, without changing slots, repositories or the type of `binds`. The table of a model belongs to
its bind's metadata, so a unit of work given several binds can route each model to its database:

```python
class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)    # in the metadata of main
    stats = async_repository(StatModel)    # in the metadata of analytics

uow = AppUnitOfWork([main, analytics], two_phase=True)
```

This is why the constructor takes a list from the start. Until two-phase commit exists, more than
one bind is refused, because the block would look atomic without being so.
///

## Delivery

Each phase is one or more pull requests into the `v1` branch, tracked by issues labelled
`v1-redesign`. Every pull request ends with `make check` passing and coverage at the configured 100%.

1. **Unit of work core**, sync and async: lifecycle, `read_only`, savepoints, hooks, the
   concurrency guard, exceptions, and the typed bind accessors. It is built in a private module and
   not exported, because the V0 repositories and unit of work depend on each other and must keep
   working until phase 2.
2. **Repositories** on top of it: new constructor, `_use_session()`, flush on write.
   The public names switch to the new unit of work, and the session handlers and the old
   construction paths are deleted here.
3. **Slots**, with typing tests.
4. **Testing module**: the fakes, built on the real unit of work code, and automatic repository mocks.
5. **User docs**: rewrite the unit of work, repository usage and life cycle pages, and remove
   the advice to keep repositories in global variables.
6. **V0 to V1 migration guide**: a final review of the page built up by the previous phases, against
   the table above and the final API.

V1 is released only when every phase is complete. The unit of work and the slot names are
exported from `sqlalchemy_bind_manager.uow`, the repositories from
`sqlalchemy_bind_manager.repository`.

The release is done when, in addition to the semantics above:

- tests show that concurrent tasks and threads using one shared unit of work never share a
  session, and that no session is retained after its block
- tests show that nested transactions are refused, and that overlapping tasks, reused worker threads
  and transactions after an exception are not
- tests show that models stay readable after a read-only block, and that exiting while a child task is
  using the transaction rolls back
- tests show that the V0 construction paths raise the documented errors
- mypy checks a module that uses `assert_type` to prove that `transaction()`
  yields `AppUnitOfWork`, that `active_uow.books` is `SQLAlchemyAsyncRepository[BookModel]`, that
  `await active_uow.books.get(1)` is `BookModel`, that a
  custom repository resolves to its own class, that `FakeUnitOfWork(AppUnitOfWork).uow` is
  `AppUnitOfWork`, and that `AppUnitOfWork` satisfies a protocol
  with a `@property` member
