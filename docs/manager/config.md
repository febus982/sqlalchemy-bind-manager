## Single database configuration

You can initialise the manager providing an instance of `SQLAlchemyConfig`

```python
from sqlalchemy_bind_manager import SQLAlchemyConfig, SQLAlchemyBindManager

config = SQLAlchemyConfig(
    engine_url="sqlite:///./sqlite.db",
    engine_options=dict(connect_args={"check_same_thread": False}, echo=True),
    session_options=dict(expire_on_commit=False),
)

sa_manager = SQLAlchemyBindManager(config)
```

The `engine_url` and the `engine_options` dictionary accept the same parameters as SQLAlchemy [create_engine()](https://docs.sqlalchemy.org/en/20/core/engines.html#sqlalchemy.create_engine)

The `session_options` dictionary accepts the same parameters as SQLAlchemy [sessionmaker()](https://docs.sqlalchemy.org/en/20/orm/session_api.html#sqlalchemy.orm.sessionmaker)

Once the bind manager is initialised we can retrieve the bind using one of these methods:

* `get_sync_bind()`: returns a `SQLAlchemyBind`
* `get_async_bind()`: returns a `SQLAlchemyAsyncBind`, see [asynchronous database engines](#asynchronous-database-engines)

Both raise `UnsupportedBindError` if the bind is of the other kind. Use `get_binds()` in code that handles both
kinds: it returns all the binds in a dictionary, by name.

The `SQLAlchemyBind` class has the following attributes:

* `engine`: The initialised SQLALchemy `Engine`
* `session_class`: The session factory, a [sessionmaker()](https://docs.sqlalchemy.org/en/20/orm/session_api.html#sqlalchemy.orm.sessionmaker) for synchronous binds, or an [async_sessionmaker()](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html#sqlalchemy.ext.asyncio.async_sessionmaker) for asynchronous binds
* `metadata`: The `MetaData` provided to the manager for this bind, or `None`. See [models setup](models.md)

`get_session()` returns a plain `Session` or `AsyncSession`, outside any unit of work: you manage its transaction and
its life cycle, see [Session usage](session.md). Prefer a [unit of work](../repository/uow.md) for application code.

### Using models after a commit

SQLAlchemy expires models after a commit by default: the next time you read an attribute, it is loaded again from
the database. That fails once the session is closed, and the unit of work closes it right after the commit.

For this reason the bind manager sets `expire_on_commit=False`, unless you provide a value in `session_options`:

| `expire_on_commit` | Reading a model after its transaction is committed and closed |
|---|---|
| `False`, the default of the bind manager | Works, and returns the values the model had at the commit |
| `True`, the default of SQLAlchemy | Raises `DetachedInstanceError` |

Both are valid choices. Use `True` if you want to prevent models from being used outside their transaction, and read
the values you need before it ends:

```python
config = SQLAlchemyConfig(
    engine_url="sqlite:///./sqlite.db",
    session_options=dict(expire_on_commit=True),
)
```

With `False`, remember that the values are not updated if the database changes later.

## Multiple databases configuration

`SQLAlchemyBindManager` accepts also multiple databases configuration, provided as a dictionary.
The dictionary keys are used as a reference name for each bind.

```python
from sqlalchemy_bind_manager import SQLAlchemyConfig, SQLAlchemyBindManager

config = {
    "default": SQLAlchemyConfig(
        engine_url="sqlite:///./sqlite.db",
        engine_options=dict(connect_args={"check_same_thread": False}, echo=True),
        session_options=dict(expire_on_commit=False),
    ),
    "secondary": SQLAlchemyConfig(
        engine_url="sqlite:///./secondary.db",
        engine_options=dict(connect_args={"check_same_thread": False}, echo=True),
        session_options=dict(expire_on_commit=False),
    ),
}

sa_manager = SQLAlchemyBindManager(config)
```

These `SQLAlchemyBindManager` methods accept the optional `bind_name` parameter:

* `get_sync_bind(bind_name="default")`
* `get_async_bind(bind_name="default")`
* `get_session(bind_name="default")`

## Asynchronous database engines

Is it possible to supply configurations for asyncio supported engines using the `async_engine` config property.

```python
from sqlalchemy_bind_manager import SQLAlchemyConfig, SQLAlchemyBindManager

config = SQLAlchemyConfig(
    engine_url="postgresql+asyncpg://scott:tiger@localhost/test",
    async_engine=True,
)

sa_manager = SQLAlchemyBindManager(config)
```

This will make sure we initialise a `SQLAlchemyAsyncBind` object, containing `AsyncEngine` and `AsyncSession`.

The interfaces are exactly the same, however you'll need to `await` the relevant functions in SQLAlchemy. E.g.:

```python
async with sa_manager.get_session() as session, session.begin():
    session.add(o)
    await session.flush()  # `o` has its primary key now
```

Note that async implementation has several differences from the sync one, make sure
to check [SQLAlchemy asyncio documentation](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html)

## Bind engines lifecycle

Use the manager as a context manager to dispose the engines, and close their pooled connections, when your
application stops:

```python
# Only synchronous engines
with SQLAlchemyBindManager(config) as sa_manager:
    ...

# Asynchronous engines, or both kinds
async with SQLAlchemyBindManager(config) as sa_manager:
    ...
```

The engines are disposed also when the block raises an exception, and the exception is propagated.

| Binds in the manager | `with` | `async with` |
|---|---|---|
| Only synchronous | Supported | Supported |
| Only asynchronous, or both kinds | Raises `UnsupportedBindError` | Supported |

Let transactions end before leaving the block: disposing an engine doesn't close the connections still in use.
A [unit of work](../repository/uow.md) closes its session when the `transaction()` block ends. Close the sessions
you get from `get_session()` yourself, and wait for background tasks and open streams to finish.

The same manager can be entered again, because SQLAlchemy engines open new connections when they are used
after disposal. This allows a global manager to be used by an application that restarts in the same process,
for example in tests.

### FastAPI

Enter the manager in the [lifespan](https://fastapi.tiangolo.com/advanced/events/) of the application:

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig

sa_manager = SQLAlchemyBindManager(
    SQLAlchemyConfig(
        engine_url="postgresql+asyncpg://scott:tiger@localhost/test",
        async_engine=True,
    )
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with sa_manager:
        yield


app = FastAPI(lifespan=lifespan)
```

### dependency-injector

Declare the manager as a `Singleton`, and enter it in a separate
[`Resource`](https://python-dependency-injector.ets-labs.org/providers/resource.html):

```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from dependency_injector.containers import DeclarativeContainer
from dependency_injector.providers import Object, Resource, Singleton
from fastapi import FastAPI
from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig


async def open_bind_manager(manager: SQLAlchemyBindManager) -> AsyncIterator[None]:
    async with manager:
        yield


class Container(DeclarativeContainer):
    bind_manager = Singleton(
        SQLAlchemyBindManager,
        config=Object(
            SQLAlchemyConfig(
                engine_url="postgresql+asyncpg://scott:tiger@localhost/test",
                async_engine=True,
            )
        ),
    )
    database_connections = Resource(open_bind_manager, bind_manager)


container = Container()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Awaitable because the container has an asynchronous resource.
    # Type checkers can't know it: they need a `# type: ignore` here.
    await container.init_resources()
    try:
        yield
    finally:
        await container.shutdown_resources()


app = FastAPI(lifespan=lifespan)
```

/// warning | Don't make the manager itself an asynchronous resource

`dependency-injector` gives a `Future` to everything that depends on an asynchronous resource, so your
repositories and units of work could not be created by synchronous code.
///

### Without a context manager

If the application never enters the manager, the engines are still disposed when:

* The manager instance is garbage collected
* The Python interpreter shuts down (via an `atexit` handler)

This is only a safety net. If you can't use a `with` block, for example because startup and shutdown are
separate functions, use [`ExitStack` or `AsyncExitStack`](https://docs.python.org/3/library/contextlib.html#contextlib.AsyncExitStack)
from the standard library:

```python
from contextlib import AsyncExitStack

stack = AsyncExitStack()


async def on_startup():
    await stack.enter_async_context(sa_manager)


async def on_shutdown():
    await stack.aclose()
```

/// warning | The safety net can't close the connections of asynchronous engines

Closing an asynchronous connection must be awaited, and the safety net runs synchronously. The pooled connections are
discarded without being closed, and SQLAlchemy can log a `MissingGreenlet` error. Use `async with` if you have
asynchronous engines.
///
