"""
An in-memory SQLite database exists only in the connection that created it,
so the helper migrates it with the application's engine, and keeps it open.
"""

import asyncio

import pytest
from alembic import command
from sqlalchemy import Column, Integer, MetaData, Table, inspect, make_url
from sqlalchemy.pool import StaticPool

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager.alembic import _is_in_memory_sqlite
from sqlalchemy_bind_manager.exceptions import InvalidConfigError

# A connection left to the garbage collector fails the test
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnraisableExceptionWarning"
)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("sqlite://", True),
        ("sqlite:///:memory:", True),
        ("sqlite+aiosqlite://", True),
        ("sqlite:///file:shared?mode=memory&cache=shared&uri=true", True),
        ("sqlite:///app.db", False),
        ("sqlite+aiosqlite:///app.db", False),
        ("postgresql://user:pw@localhost/db", False),
    ],
)
def test_is_in_memory_sqlite(url, expected):
    assert _is_in_memory_sqlite(make_url(url)) is expected


def _manager(is_async: bool) -> SQLAlchemyBindManager:
    metadata = MetaData()
    Table("default_items", metadata, Column("id", Integer, primary_key=True))
    driver = "sqlite+aiosqlite" if is_async else "sqlite"
    return SQLAlchemyBindManager(
        config=SQLAlchemyConfig(
            engine_url=f"{driver}://",
            engine_options={
                "poolclass": StaticPool,
                "connect_args": {"check_same_thread": False},
            },
            async_engine=is_async,
        ),
        metadata=metadata,
    )


def test_sync(alembic_project, created_engines):
    manager = _manager(is_async=False)
    engine = manager.get_sync_bind().engine
    config = alembic_project(manager)

    command.revision(config, message="init", autogenerate=True)
    command.upgrade(config, "head")

    assert created_engines == []
    assert "default_items" in inspect(engine).get_table_names()
    engine.dispose()


async def _table_names(engine) -> list[str]:
    async with engine.connect() as conn:
        return await conn.run_sync(lambda c: inspect(c).get_table_names())


async def test_async_running_loop(alembic_project, created_engines):
    manager = _manager(is_async=True)
    engine = manager.get_async_bind().engine
    config = alembic_project(manager)
    assert await _table_names(engine) == []

    command.revision(config, message="init", autogenerate=True)
    command.upgrade(config, "head")

    assert created_engines == []
    assert "default_items" in await _table_names(engine)
    await engine.dispose()


async def test_async_to_thread(alembic_project, created_engines):
    manager = _manager(is_async=True)
    engine = manager.get_async_bind().engine
    config = alembic_project(manager)
    assert await _table_names(engine) == []

    await asyncio.to_thread(command.revision, config, message="init", autogenerate=True)
    await asyncio.to_thread(command.upgrade, config, "head")

    assert created_engines == []
    assert "default_items" in await _table_names(engine)
    await engine.dispose()


async def test_sync_default_pool_from_running_loop(alembic_project, created_engines):
    """
    SQLAlchemy's default pool for in-memory SQLite gives each thread its own
    connection, so its own database: the migration must stay in this thread.
    """
    metadata = MetaData()
    Table("default_items", metadata, Column("id", Integer, primary_key=True))
    manager = SQLAlchemyBindManager(
        config=SQLAlchemyConfig(engine_url="sqlite://"), metadata=metadata
    )
    engine = manager.get_sync_bind().engine
    config = alembic_project(manager)

    command.revision(config, message="init", autogenerate=True)
    command.upgrade(config, "head")

    assert "default_items" in inspect(engine).get_table_names()
    engine.dispose()


async def test_mixed_with_sync_default_pool_from_running_loop(alembic_project):
    """
    With an async bind, a running loop moves the migration to another
    thread, where this sync bind would reach another, empty database.
    """
    metadata = {"default": MetaData(), "other": MetaData()}
    manager = SQLAlchemyBindManager(
        config={
            "default": SQLAlchemyConfig(engine_url="sqlite://"),
            "other": SQLAlchemyConfig(
                engine_url="sqlite+aiosqlite://", async_engine=True
            ),
        },
        metadata=metadata,
    )
    config = alembic_project(manager)

    with pytest.raises(InvalidConfigError, match="StaticPool"):
        command.upgrade(config, "head")
    await manager.get_async_bind("other").engine.dispose()
    manager.get_sync_bind().engine.dispose()
