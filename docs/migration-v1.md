# Migrating from v0 to v1

/// admonition | Version 1 is in development
    type: warning

This page lists the changes already available in v1, and grows with each one.
The [V1 redesign](designs/v1-redesign.md#breaking-changes) describes the ones still to come.
///

## Update SQLAlchemy

v1 requires SQLAlchemy 2.0.22 or later, while v0 accepted any 2.0 version.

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

If your `env.py` declares its own models on `bind.declarative_base`, use a base class with the same
metadata instead:

```python
class Base(DeclarativeBase):
    metadata = target_metadata[name]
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
