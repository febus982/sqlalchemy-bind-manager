"""
The tests of this package run on SQLite, PostgreSQL and MySQL, see
tests/databases.py.
"""

import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest import mock

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from sqlalchemy import Column, Integer, MetaData, Table

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from tests.databases import Databases

# The tests use the documented template, so the docs cannot drift from what is tested
SCRIPT_TEMPLATE = (
    Path(__file__).parents[2] / "docs" / "manager" / "alembic" / "script.py.mako"
)

ENV_PY = """\
from alembic import context

from sqlalchemy_bind_manager.alembic import run_migrations

run_migrations(
    context.config.attributes["manager"],
    **context.config.attributes["kwargs"],
)
"""


@pytest.fixture
def sqlite_databases(tmp_path) -> Databases:
    return Databases("sqlite", None, tmp_path)


@pytest.fixture
def make_manager(databases) -> Iterator[Callable[..., SQLAlchemyBindManager]]:
    """
    Builds a manager from `{bind_name: is_async}`, with a database per bind
    and one `<bind_name>_items` table in each bind's metadata.

    Tests that use an asynchronous engine of the manager dispose it
    themselves, in their event loop.
    """
    managers = []

    def _make(binds: dict[str, bool]) -> SQLAlchemyBindManager:
        config = {}
        metadata = {}
        for name, is_async in binds.items():
            config[name] = SQLAlchemyConfig(
                engine_url=databases.url(name, is_async=is_async),
                async_engine=is_async,
            )
            metadata[name] = MetaData()
            Table(
                f"{name}_items",
                metadata[name],
                Column("id", Integer, primary_key=True),
            )
        manager = SQLAlchemyBindManager(config=config, metadata=metadata)
        managers.append(manager)
        return manager

    yield _make
    for manager in managers:
        # Synchronous disposal: closes sync connections, drops async ones
        manager._dispose_engines()


@pytest.fixture
def alembic_project(tmp_path) -> Callable[..., Config]:
    """
    Creates an Alembic project whose env.py calls `run_migrations()`
    with the manager and keyword arguments stored in the config.
    """

    def _make(manager: SQLAlchemyBindManager, **kwargs) -> Config:
        script_dir = tmp_path / "migrations"
        (script_dir / "versions").mkdir(parents=True)
        (script_dir / "env.py").write_text(ENV_PY)
        shutil.copy(SCRIPT_TEMPLATE, script_dir / "script.py.mako")

        config = Config()
        config.set_main_option("script_location", str(script_dir))
        config.set_main_option("revision_environment", "true")
        config.attributes["manager"] = manager
        config.attributes["kwargs"] = kwargs
        return config

    return _make


@pytest.fixture
def configure_spy():
    """Records the keyword arguments of every `context.configure()` call."""
    with mock.patch.object(
        EnvironmentContext,
        "configure",
        autospec=True,
        side_effect=EnvironmentContext.configure,
    ) as spy:
        yield spy


@pytest.fixture
def created_engines():
    """Records the engines `run_migrations()` creates."""
    engines = []
    original = SQLAlchemyBindManager._create_engine

    def create(self, bind_name):
        engine = original(self, bind_name)
        engines.append(engine)
        return engine

    with mock.patch.object(SQLAlchemyBindManager, "_create_engine", create):
        yield engines
