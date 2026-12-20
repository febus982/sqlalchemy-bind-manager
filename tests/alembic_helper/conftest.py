import shutil
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from sqlalchemy import Column, Integer, MetaData, Table

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig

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
def make_manager(tmp_path) -> Callable[..., SQLAlchemyBindManager]:
    """
    Builds a manager from `{bind_name: is_async}`, with a SQLite file
    per bind and one `<bind_name>_items` table in each bind's metadata.
    """

    def _make(binds: dict[str, bool]) -> SQLAlchemyBindManager:
        config = {}
        metadata = {}
        for name, is_async in binds.items():
            driver = "sqlite+aiosqlite" if is_async else "sqlite"
            config[name] = SQLAlchemyConfig(
                engine_url=f"{driver}:///{tmp_path / name}.db",
                async_engine=is_async,
            )
            metadata[name] = MetaData()
            Table(
                f"{name}_items",
                metadata[name],
                Column("id", Integer, primary_key=True),
            )
        return SQLAlchemyBindManager(config=config, metadata=metadata)

    return _make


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
