# Unit of work

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](../migration-v1.md).
///

The unit of work is the recommended way to use repositories, even when the code needs only one. It gives you:

* **Typed repositories**: each repository is an attribute of your unit of work class, with its precise type.
* **Transactions you control**: everything in a block commits together, or rolls back together.
* **Read-only transactions**, which refuse writes instead of committing them.
* **After-commit hooks** and **savepoints**, for side effects and partial rollbacks.
* **Tests without a database**, with [`FakeUnitOfWork`](../testing.md).

```text
SQLAlchemyBindManager     engines and sessions configuration     created once, for the application
        |  get_sync_bind() / get_async_bind()
        v
AppUnitOfWork             the bind, declared repositories        created once, shared by threads and tasks
        |  transaction()
        v
active_uow                one session, one transaction           one `with` block
        |  active_uow.books
        v
repositories              queries and model mapping              the same block
```

The examples on this page are asynchronous. The synchronous API is the same, with `UnitOfWork`, `repository()`,
`with` instead of `async with`, and no `await`.

## Declare the unit of work

Declare one class with every repository your application uses, then create it with the bind:

```python
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, async_repository


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookRepository)  # a repository class, which sets `_model`
    orders = async_repository(OrderModel)  # a model, using the generic repository


uow = AppUnitOfWork([sa_manager.get_async_bind()])
```

`async_repository()` takes a mapped model, to use the generic `SQLAlchemyAsyncRepository`, or a repository class
that sets `_model`, see [Custom repositories](custom.md). Its synchronous mirror is `repository()`.

The unit of work you create holds only the bind, and has no session. Create it once, in a module or in your
dependency injection container, and share it between threads and asyncio tasks.

/// warning | Don't add attributes to the class

Declare only repositories on your class. The object is shared, so every transaction would see the value of any other attribute: data of one
request could reach another. Keep that data in the code that opens the transaction, and use [after-commit hooks](#after-commit-hooks)
for what must happen once it is saved.

Overriding `transaction()` is fine, for example to translate the errors of the database.
///

/// note | One bind for each unit of work

The constructor takes a list with exactly one bind. Writing to several databases atomically needs two-phase commit,
which is not supported. To use several databases, create a unit of work for each.
///

## Run a transaction

`transaction()` opens a session and a transaction, and yields an **active unit of work**: a copy of your class
where the repositories can be used.

```python
async with uow.transaction() as active_uow:
    book = await active_uow.books.get(book_id)
    book.available = False
    await active_uow.books.save(book)
    await active_uow.orders.save(OrderModel(book_id=book.id))
```

| The block | Database |
|---|---|
| ends without an error | `COMMIT` |
| raises an exception | `ROLLBACK`, and the exception propagates |

The session is closed when the block ends, and its connection goes back to the pool.

Inside the block:

* **Repositories are typed.** `active_uow.books` is a `BookRepository`, so its custom methods type check.
* **Repositories are built on first use**, and reused for the rest of the block.
* **Writes flush at once.** `save()`, `save_many()`, `delete()` and `delete_many()` flush, so primary keys are
  populated and constraint errors are raised by the call. Nothing is committed until the block ends.
* **Every model loaded in the block is tracked.** A changed model is stored by the commit, even if you don't pass it
  to `save()`.

Repositories and the other features below are available only on the object yielded by `transaction()`. Using them on
`uow`, or on `active_uow` after its block, raises `NoActiveTransactionError`.

/// tip | Name it `active_uow`, not `uow`

In a function that uses a module-level `uow`, `async with uow.transaction() as uow:` makes `uow` local to the whole
function, and `uow.transaction()` raises `UnboundLocalError` before the block starts.
///

### Keep transactions short

A transaction holds a database connection from its first query until the block ends. Do slow work, such as calls to
other services, before or after the block:

```python
quote = await pricing.get_quote(book_id)  # no transaction open

async with uow.transaction() as active_uow:
    order = await active_uow.orders.save(OrderModel(book_id=book_id, price=quote))
```

Models stay readable after the block, because the bind manager sets `expire_on_commit=False`. See
[Using models after a commit](../manager/config.md#using-models-after-a-commit).

## Read-only transactions

Use `read_only=True` for blocks that only read:

```python
async with uow.transaction(read_only=True) as active_uow:
    books = await active_uow.books.find(search_params={"available": True})
```

The block ends with a rollback, so nothing is stored, and a mistaken write raises `ReadOnlyTransactionError` instead
of being committed or discarded silently:

* a repository write, or any flush with pending changes
* `session.execute()` with an `insert()`, `update()` or `delete()`
* leaving the block with a changed model that was never saved
* registering an after-commit hook

Textual SQL is not detected, and is rolled back without an error. This is not a database-level guarantee: if the
database must refuse writes, create a second unit of work with a bind that connects with a read-only role or to a
replica, `AppUnitOfWork([replica_bind])`.

## After-commit hooks

Register a side effect, such as sending an email or publishing an event, to run once the transaction is committed:

```python
async with uow.transaction() as active_uow:
    order = await active_uow.orders.save(OrderModel(book_id=book_id))
    active_uow.after_commit(lambda: mailer.send_confirmation(order))
```

* Hooks run after a successful commit, one at a time, in the order they were registered.
* With `AsyncUnitOfWork`, hooks may be plain functions returning `None` or functions returning an awaitable
  (such as an `async def` function or a lambda calling one). Awaitable results are awaited. With
  `UnitOfWork`, hooks are plain functions.
* Synchronous hooks in `AsyncUnitOfWork` run on the event loop: keep them quick and use
  `asyncio.to_thread()` inside an async hook for blocking work.
* They don't run if the block raises, or if the commit fails.
* If a hook fails, `AfterCommitHookError` is raised, with the original error as its cause, and the remaining hooks
  don't run. The transaction is already committed: **don't retry it**.
* The transaction is over when hooks run. A hook that needs the database opens a new transaction.

/// warning | Hooks are not durable

If the process stops between the commit and the hook, the side effect is lost. When that is not acceptable, save
the event in an outbox table, in the same transaction as the data, and publish it from another process.
///

## Savepoints

A failed write ends the transaction: the block raises `PendingRollbackError` when it exits, even if you catch the
error. On databases such as PostgreSQL, so does any statement that fails, a query included. To recover from a failure and continue, run the call in a savepoint, and catch the error outside it:

```python
async with uow.transaction() as active_uow:
    await active_uow.orders.save(order)
    try:
        async with active_uow.savepoint():
            await active_uow.audit.save(entry)  # can fail without losing the order
    except IntegrityError:
        logger.warning("audit entry skipped")
```

A savepoint can't recover from a deadlock on MySQL, which rolls back the whole transaction: the block raises
`PendingRollbackError`. Let the error leave the block, and run the transaction again.

Hooks registered inside a savepoint that rolls back are discarded with it.

/// warning | SQLite with `pysqlite` and `aiosqlite`

By default these drivers don't send `BEGIN` until the first write, so a savepoint opened before any write is not
rolled back with the transaction. Write first, or [let SQLAlchemy begin the transactions](../migration-v1.md#savepoints-with-sqlite). See also
[SQLAlchemy's notes on SQLite transactions](https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#sqlite-transactions).
///

## Run your own SQL

`use_session()` yields the session of the transaction, for statements the repositories don't cover:

```python
async with uow.transaction() as active_uow:
    await active_uow.books.save(book)
    async with active_uow.use_session() as session:
        await session.execute(update(AuthorModel).values(active=True))
```

The statements are part of the transaction. Don't call `commit()` or `rollback()` on the session: the unit of work
does it. Don't `yield` inside the block, and don't share the session with other tasks.

## One transaction at a time

Each call to `transaction()` opens a new session and a new transaction. Opening one inside another block of the same
unit of work raises `TransactionAlreadyActiveError`, because the two would commit separately:

```python
async with uow.transaction() as active_uow:
    await reserve(book_id)  # opens uow.transaction() too: TransactionAlreadyActiveError
```

Pass `active_uow` to the code that runs inside the block instead. Who opens the transaction, and how to type what you
pass, is covered in [Depend on the repositories you use](dependency_injection.md).

When you really need an independent transaction, for example for an audit row that must be stored even if the main
transaction rolls back, create a second unit of work: `AppUnitOfWork([bind])`.

### Concurrency

A transaction runs one operation at a time, on one connection. Running repository methods of the same `active_uow`
in parallel, for example with `asyncio.gather()`, raises `ConcurrentSessionError`. So does any other query on its
session while another task or thread uses it: a [lazy load](relationships.md#lazy-loading), or a `session.execute()`.

/// details | Why this is an error
    type: tip

Parallel queries in one transaction are never faster: its connection runs one statement at a time. They are also
unsafe, and SQLAlchemy doesn't always detect them:

* One task can store the half-finished changes of another, because a query first writes the pending changes.
* The block can commit while a task is still working, so nobody knows what was stored.
* The session can break, and its connection doesn't return to the pool.

The unit of work refuses the second operation before it touches the session, so the transaction stays usable.
///

To run queries in parallel, give each task its own transaction:

```python
async def load(book_id: int) -> BookModel:
    async with uow.transaction(read_only=True) as active_uow:
        return await active_uow.books.get(book_id)


books = await asyncio.gather(load(1), load(2))  # two transactions, two connections
```

Wait for child tasks before leaving the block: a block that ends while another task is running an operation raises
`ConcurrentSessionError`, and nothing is committed.

## Swap a repository

Redeclare the slot on a subclass, for example to use a different repository in integration tests. For the type
checker, the new repository must be a subclass of the one it replaces:

```python
class SlowBookRepository(BookRepository):
    _max_query_limit = 5


class TestUnitOfWork(AppUnitOfWork):
    books = async_repository(SlowBookRepository)
```

When a repository needs more constructor arguments, declare it with `RepositorySlot` and a factory that receives the
active unit of work:

```python
from sqlalchemy_bind_manager.uow import RepositorySlot


def build_orders(uow: AsyncUnitOfWork) -> OrderRepository:
    return OrderRepository(uow=uow, clock=clock)


class AppUnitOfWork(AsyncUnitOfWork):
    orders = RepositorySlot(build_orders, is_async=True)
```

A lambda works too. With mypy older than 2.0, an async lambda also needs the attribute to be annotated, otherwise
mypy reports a false `arg-type` error:

```python
class AppUnitOfWork(AsyncUnitOfWork):
    orders: RepositorySlot[OrderRepository] = RepositorySlot(
        lambda uow: OrderRepository(uow=uow, clock=clock), is_async=True
    )
```

Mistakes in the declaration are raised when the class is defined: an asynchronous repository on a `UnitOfWork`, or the
reverse, raises `TypeError`, and a model that is not mapped raises `InvalidModelError`.

## Columns computed by the database on update

After an `UPDATE`, SQLAlchemy does not read back a column whose new value is computed by the database, such as
`onupdate=func.now()` or a `server_onupdate`. Reading it raises `MissingGreenlet` inside an async block, and `DetachedInstanceError` after
any block. Set `eager_defaults` on the model to load the value during the flush:

```python
class BookModel(Base):
    __tablename__ = "books"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
```

## Lazy loading

Inside a synchronous block, relationships load lazily as in plain SQLAlchemy. After the block the session is closed,
and reading a relationship that was never loaded raises `DetachedInstanceError`.

In asynchronous code, reading an unloaded relationship raises `MissingGreenlet` even inside the block, unless you
[await it with `AsyncAttrs`](relationships.md#asynchronous-repositories).

Define eager loading in the relationships you always need, and name the others when you read the models, with
`load=["author"]`. See [Relationships](relationships.md) for when lazy loading can be used, and how to map each relationship.
