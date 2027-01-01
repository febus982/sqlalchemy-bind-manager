## Using Alembic with SQLAlchemy bind manager

[Alembic](https://alembic.sqlalchemy.org/en/latest/) is a database migration tool widely used with
SQLAlchemy. Its templates support either synchronous or asynchronous engines, and either one database
or several, but not all of them at once.

`run_migrations()` runs the migrations of every bind of a `SQLAlchemyBindManager`, synchronous,
asynchronous or both, so your `env.py` only has to provide the manager:

```python
from sqlalchemy_bind_manager.alembic import run_migrations

run_migrations(sa_manager)
```

The bind names come from the manager only: you don't list them again in the Alembic configuration.

/// admonition | Requirements
    type: info

Install this package with its `alembic` extra: `pip install "sqlalchemy-bind-manager[alembic]"`.
`run_migrations()` works with Alembic 1.10 or later, and the `pyproject.toml` configuration below
needs Alembic 1.16 or later.
///

## Setup

Create the Alembic project with the `pyproject` template:

```shell
alembic init -t pyproject migrations
```

Then:

1. In the `[tool.alembic]` section of `pyproject.toml`, add `revision_environment = true`.
2. Replace `migrations/env.py` and `migrations/script.py.mako` with the files below.
3. The generated `alembic.ini` only configures logging. Remove its `sqlalchemy.url` line: the URLs
   come from the manager.

/// details | pyproject.toml
``` toml
--8<-- "docs/manager/alembic/pyproject.toml"
```
///

`revision_environment = true` makes Alembic run `env.py` for every `alembic revision`, also without
`--autogenerate`. `env.py` gives the bind names to `script.py.mako`, which writes a pair of functions
for each bind. Without it, `alembic revision` fails, and the traceback file named in Alembic's error
asks to set it.

/// details | Using alembic.ini only
If you don't use `pyproject.toml`, create the project with `alembic init migrations`, and add
`revision_environment = true` to the `[alembic]` section of `alembic.ini`:

``` ini
[alembic]
script_location = %(here)s/migrations
revision_environment = true
```
///

## env.py

Import the modules containing your models before calling `run_migrations()`, otherwise Alembic
doesn't see their tables. Each bind needs metadata, see [models setup](models.md): if a bind has no
models, provide an empty `MetaData()`.

/// details | env.py
``` py
--8<-- "docs/manager/alembic/env.py"
```
///

## script.py.mako

Each revision file has an `upgrade_<bind name>()` and a `downgrade_<bind name>()` function for each
bind. Bind names must be valid in a Python function name (letters, digits and underscores):
`run_migrations()` raises `InvalidConfigError` otherwise.

/// details | script.py.mako
``` py
--8<-- "docs/manager/alembic/script.py.mako"
```
///

## How migrations run

Online, every bind gets a connection and a transaction. After every bind is migrated, all the
transactions are committed; if a migration fails, or you interrupt it, all are rolled back. The
commits are separate, so a failure during the commits can leave some databases migrated and others
not. With two-phase transactions, every database first confirms it can commit: if a commit then
fails, the others stay committed and the failed one stays prepared, and the error log names its
transaction, for you to commit on the database.

`run_migrations()` doesn't use your manager's engines. It creates its own engine for each bind,
with the same configuration, and disposes it when the migrations end. Your engines' connections are
neither used nor closed, so you can run migrations from your application, for example with Alembic's
`command.upgrade()`, from synchronous code, asynchronous code or `asyncio.to_thread()`.

* Event listeners you registered on your engines, for example to set a schema or a password when
  connecting, are not on these engines. Configure them with `engine_options` instead, for example
  `connect_args`, or with the `creator` and `pool` options. A listener that you need can be registered in
  `env.py` on the `Engine` class of SQLAlchemy, instead of on one engine.
* An in-memory SQLite database exists only in your engine's connection, so `run_migrations()` uses
  your engine for it, and doesn't dispose it. If your manager also has asynchronous binds, and you
  run migrations from asynchronous code, they run in another thread: give the in-memory database
  `poolclass=StaticPool`, so every thread gets the same connection, or `run_migrations()` raises
  `InvalidConfigError`.

Offline (`alembic upgrade --sql`), the SQL of each bind is written to `<bind name>.sql`, in the
working directory.

## Options

```python
run_migrations(sa_manager, use_twophase=True, compare_type=False)
```

* `use_twophase`: use two-phase transactions, which the databases must support (PostgreSQL needs
  `max_prepared_transactions` above 0). MySQL refuses DDL statements in a two-phase transaction,
  because they commit implicitly: don't use this option with MySQL.
* Any other keyword argument is passed to every `context.configure()` call, for example
  `compare_type` or `include_object`. The arguments `run_migrations()` sets itself raise `TypeError`:
  `connection`, `url`, `target_metadata`, `upgrade_token`, `downgrade_token` and `output_buffer`.
