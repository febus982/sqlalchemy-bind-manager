# SQLAlchemy bind manager

> **🧪 Version 1 is in beta.** It brings a redesigned unit of work and includes breaking changes. Try it, and
> [report any problem](https://github.com/febus982/sqlalchemy-bind-manager/issues). To upgrade from v0, follow the
> [migration guide](https://febus982.github.io/sqlalchemy-bind-manager/v1-dev/migration-v1/).
>
> This page describes v1. The latest stable release is still [v0.15](https://github.com/febus982/sqlalchemy-bind-manager/tree/v0.15.0),
> whose bugs are no longer being fixed.

![Static Badge](https://img.shields.io/badge/Python-3.11_%7C_3.12_%7C_3.13_%7C_3.14_%7C_3.15-blue?logo=python&logoColor=white)
[![Stable Version](https://img.shields.io/pypi/v/sqlalchemy-bind-manager?color=blue)](https://pypi.org/project/sqlalchemy-bind-manager/)
[![stability-beta](https://img.shields.io/badge/stability-beta-33bbff.svg)](https://github.com/mkenney/software-guides/blob/master/STABILITY-BADGES.md#beta)

[![Python tests](https://github.com/febus982/sqlalchemy-bind-manager/actions/workflows/python-tests.yml/badge.svg?branch=main)](https://github.com/febus982/sqlalchemy-bind-manager/actions/workflows/python-tests.yml)
[![Coverage](https://raw.githubusercontent.com/febus982/sqlalchemy-bind-manager/python-coverage-comment-action-data/badge.svg)](https://github.com/febus982/sqlalchemy-bind-manager/tree/python-coverage-comment-action-data)

[![Checked with mypy](https://www.mypy-lang.org/static/mypy_badge.svg)](https://mypy-lang.org/)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/charliermarsh/ruff/main/assets/badge/v1.json)](https://github.com/charliermarsh/ruff)
[![security: bandit](https://img.shields.io/badge/security-bandit-yellow.svg)](https://github.com/PyCQA/bandit)

This package provides an easy way to configure and use SQLAlchemy engines and sessions
without depending on frameworks.

It is composed by two main components:

* A manager class for SQLAlchemy engine and session configuration
* A typed unit of work, with repositories for model retrieval and persistence

## Installation

Name the version to install the beta. Without it, you get v0 on most versions of Python:

```bash
pip install "sqlalchemy-bind-manager>=1.0.0b1"
```

To run migrations with [Alembic](https://febus982.github.io/sqlalchemy-bind-manager/v1-dev/manager/alembic/):

```bash
pip install "sqlalchemy-bind-manager[alembic]>=1.0.0b1"
```

## Components maturity

[//]: # (https://github.com/mkenney/software-guides/blob/master/STABILITY-BADGES.md)
* [![stability-beta](https://img.shields.io/badge/stability-beta-33bbff.svg)](https://github.com/mkenney/software-guides/blob/master/STABILITY-BADGES.md#beta) **SQLAlchemy manager:** Implementation is mostly finalised, needs testing in production.
* [![stability-beta](https://img.shields.io/badge/stability-beta-33bbff.svg)](https://github.com/mkenney/software-guides/blob/master/STABILITY-BADGES.md#beta) **Unit of work and repositories:** Implementation is mostly finalised, needs testing in production. A unit of work covers a single database: distributed transactions across different engines are not supported.

## Documentation

The complete documentation can be found [here](https://febus982.github.io/sqlalchemy-bind-manager/v1-dev/)

To upgrade an application from v0, follow the
[migration guide](https://febus982.github.io/sqlalchemy-bind-manager/v1-dev/migration-v1/). It is written for people and
for coding agents.

## SQLAlchemy manager

Declare your models with SQLAlchemy, and initialise the manager providing an instance of `SQLAlchemyConfig`:

```python
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig


class Base(DeclarativeBase):
    pass


class BookModel(Base):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]


class AuthorModel(Base):
    __tablename__ = "authors"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


config = SQLAlchemyConfig(
    engine_url="sqlite:///./sqlite.db",
    engine_options=dict(connect_args={"check_same_thread": False}, echo=True),
)

# The metadata is optional, it's used to integrate Alembic
sa_manager = SQLAlchemyBindManager(config, metadata=Base.metadata)
```

The bind manager holds the engines: create it once, when the application starts, and use it as a
context manager to close the connections on shutdown.

* The `engine_url` and `engine_options` accept the same parameters as SQLAlchemy [create_engine()](https://docs.sqlalchemy.org/en/20/core/engines.html#sqlalchemy.create_engine)
* The `session_options` dictionary accepts the same parameters as SQLAlchemy [sessionmaker()](https://docs.sqlalchemy.org/en/20/orm/session_api.html#sqlalchemy.orm.sessionmaker)
* `async_engine=True` creates an asynchronous engine, with `AsyncSession`
* A dictionary of configurations, by name, configures [multiple databases](https://febus982.github.io/sqlalchemy-bind-manager/v1-dev/manager/config/)
* [Imperative model declaration](https://febus982.github.io/sqlalchemy-bind-manager/v1-dev/manager/models/) is also supported

## Unit of work

Declare a unit of work class with the repositories your application uses, and create it once with the bind:

```python
from sqlalchemy_bind_manager.repository import SQLAlchemyRepository
from sqlalchemy_bind_manager.uow import UnitOfWork, repository


class BookRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel

    def find_by_title(self, title: str) -> list[BookModel]:
        return self.find(search_params={"title": title})


class AppUnitOfWork(UnitOfWork):
    books = repository(BookRepository)   # a custom repository
    authors = repository(AuthorModel)    # the generic repository for a model


uow = AppUnitOfWork([sa_manager.get_sync_bind()])
```

Each transaction is a block. It commits when the block ends, or rolls back if it raises:

```python
with uow.transaction() as active_uow:
    book = active_uow.books.get(1)        # typed as BookModel
    book.title = "New title"
    active_uow.books.save(book)
    active_uow.authors.save(AuthorModel(name="Jane"))
# both are committed here

with uow.transaction(read_only=True) as active_uow:
    books = active_uow.books.find_by_title("Dune")   # writes raise an error, and nothing is committed
```

The unit of work is the recommended way to use repositories, even with a single one:

* **Typed repositories**: `active_uow.books` is a `BookRepository`, custom methods included.
* **Transactions you control**: the calls in a block commit together, or fail together.
* **Read-only transactions**, which refuse writes instead of committing them.
* **After-commit hooks** and **savepoints**, with `active_uow.after_commit()` and `active_uow.savepoint()`.
* **Tests without a database**: `FakeUnitOfWork`, from `sqlalchemy_bind_manager.testing`, replaces the repositories
  with mocks.

The asynchronous API is the same, with `async_engine=True` in the configuration, `get_async_bind()`,
`AsyncUnitOfWork`, `async_repository()`, `SQLAlchemyAsyncRepository`, `async with` and `await`.

The repositories provide methods for common use cases:

* `get` and `get_many`: Retrieve models by primary key
* `save` and `save_many`: Persist models
* `delete` and `delete_many`: Delete models
* `find`: Search for a list of models (basically an adapter for SELECT queries)
* `paginated_find`: Search for a list of models, with pagination support
* `cursor_paginated_find`: Search for a list of models, with cursor based pagination support, in any order

A repository can also be built with a bind, `BookRepository(bind=sa_manager.get_sync_bind())`, to run each call
in a transaction of its own. See
[Repositories built with a bind](https://febus982.github.io/sqlalchemy-bind-manager/v1-dev/repository/usage/#repositories-built-with-a-bind)
for the differences.
