# Components life cycle

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](migration-v1.md).
///

| Component | Create it | Share it between threads and tasks |
|---|---|---|
| `SQLAlchemyBindManager` | once, when the application starts | yes |
| Models | once, when their module is imported | yes |
| Unit of work | once, with the bind | yes |
| `active_uow`, yielded by `transaction()` | for each transaction | no |
| Repositories | never: the unit of work builds them in each transaction | no |

## Bind manager

The `SQLAlchemyBindManager` holds the SQLAlchemy engines, which are meant to last as long as the application.
From the SQLAlchemy documentation:

> The Engine is intended to normally be a permanent fixture established up-front
> and maintained throughout the lifespan of an application.

Create it when the application starts, and use it as a context manager around the execution of your application, to
[close the connections on shutdown](manager/config.md#bind-engines-lifecycle).

## Models

Models are mapped once per process, usually when their module is imported, and don't depend on the bind manager. If
you need to create the manager again, for example in each test or when an application restarts in the same process,
[provide the same metadata](manager/models.md) to the new one.

## Unit of work

The [unit of work](repository/uow.md) you create holds only the bind, and has no session. Create it once, in a module
or in your dependency injection container, and share it between threads and asyncio tasks:

```python
uow = AppUnitOfWork([sa_manager.get_async_bind()])
```

Creating it is cheap, so scripts and tests can also create one where they need it.

## Transactions

Each call to `uow.transaction()` creates a session, and yields an active unit of work, `active_uow`, that belongs to
that block. The session is closed, and its connection goes back to the pool, when the block ends.

[SQLAlchemy recommends](https://docs.sqlalchemy.org/en/20/orm/session_basics.html#when-do-i-construct-a-session-when-do-i-commit-it-and-when-do-i-close-it)
keeping the session life cycle separate from the functions that access the data. Open the transaction at the start
of a logical operation, such as a use case, a CLI command or a message handler, and pass `active_uow` to the code that
runs inside it. See [Depend on the repositories you use](repository/dependency_injection.md).

Don't keep `active_uow` after its block, and don't use it from several tasks or threads at the same time: give each
task its own transaction.

/// tip | Keep transactions short

A transaction holds a database connection until its block ends. Do slow work, such as calls to other services,
before or after the block.
///

## Repositories

Don't create repositories yourself, and don't keep them in global variables: declare them on the unit of work class,
and use them as `active_uow.books`. The repository is built the first time the block uses it, and belongs to that
transaction.

[Repositories built with a bind](repository/usage.md#repositories-built-with-a-bind) have no session of their own:
each call opens and closes a transaction. They can be created once and shared, but models they return are detached,
except [those of an open stream](repository/streaming.md#repositories-built-with-a-bind), and two calls never share a
transaction.

## Models and sessions

A model belongs to the session that loaded it. After the block, it is detached: the attributes that were loaded stay
readable, because the bind manager sets `expire_on_commit=False`, but relationships that were not loaded raise.
Define eager loading in the relationship, or name the ones you need in `load=`: see
[Relationships](repository/relationships.md).

Don't share models loaded in one transaction with other threads or tasks while the transaction is open. To change a
model loaded in an earlier block, save it in a new block, without loading the same row again there.
