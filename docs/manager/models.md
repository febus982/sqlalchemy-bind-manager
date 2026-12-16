## Models configuration

Models are plain [SQLAlchemy models](https://docs.sqlalchemy.org/en/20/orm/mapping_styles.html), and
don't depend on the bind manager. Map them at module level, and pass their metadata to the manager:

```python
from sqlalchemy import String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig


class Base(DeclarativeBase):
    pass


class MyModel(Base):
    __tablename__ = "my_model"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(30))


sa_manager = SQLAlchemyBindManager(
    SQLAlchemyConfig(engine_url="sqlite:///./sqlite.db"),
    metadata=Base.metadata,
)
```

The `metadata` is only used by `get_bind_mappers_metadata()`, for example to
[integrate Alembic](alembic.md). You can omit it if you don't use that method: engines, sessions and
repositories work without it.

## Imperative mapping

Create your own `registry`, and pass its metadata to the manager:

```python
from dataclasses import dataclass

from sqlalchemy import Column, Integer, String, Table
from sqlalchemy.orm import registry

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig


@dataclass
class MyModel:
    name: str
    id: int | None = None


mapper_registry = registry()

my_model_table = Table(
    "my_model",
    mapper_registry.metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(30)),
)

mapper_registry.map_imperatively(MyModel, my_model_table)

sa_manager = SQLAlchemyBindManager(
    SQLAlchemyConfig(engine_url="sqlite:///./sqlite.db"),
    metadata=mapper_registry.metadata,
)
```

/// warning | Map each class only once

SQLAlchemy raises an error if a class is mapped twice in the same process. Python runs a module only
once, so mapping at module level is enough to avoid it. If you prefer to map in a function, decorate it
with [`functools.cache`](https://docs.python.org/3/library/functools.html#functools.cache), so that
calling it again has no effect.
///

To use both styles together, map on the registry of the declarative base:

```python
tags_table = Table("tags", Base.metadata, Column("id", Integer, primary_key=True))

Base.registry.map_imperatively(Tag, tags_table)
```

## Multiple databases

Use a separate declarative base, or registry, for each group of models, and pass the metadata by bind name:

```python
class Base(DeclarativeBase):
    pass


class AnalyticsBase(DeclarativeBase):
    pass


sa_manager = SQLAlchemyBindManager(
    config={
        "default": SQLAlchemyConfig(engine_url="sqlite:///./sqlite.db"),
        "analytics": SQLAlchemyConfig(engine_url="sqlite:///./analytics.db"),
    },
    metadata={
        "default": Base.metadata,
        "analytics": AnalyticsBase.metadata,
    },
)
```

Binds can also share the same metadata, for example a main database and a replica.

## Models without a database

Mapping the models and creating a manager don't connect to the database, and don't create any table.
In tests that don't need a database you can use an empty configuration. Metadata for a bind that is
not configured is ignored:

```python
sa_manager = SQLAlchemyBindManager(config={}, metadata={"default": Base.metadata})
```
