# Migrating from v0 to v1

/// admonition | Version 1 is in development
    type: warning

This page lists the changes already available in v1, and grows with each one.
The [V1 redesign](designs/v1-redesign.md#breaking-changes) describes the ones still to come.
///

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

Use `get_binds()`, which returns all the binds by name. If your Alembic `env.py` is based on
[our example](manager/alembic.md), it needs this change:

```python
# v0
engine = sa_manager.get_bind(name).engine

# v1
engine = sa_manager.get_binds()[name].engine
```

An unknown name raises a `KeyError` here, instead of `NotInitializedBindError`.
