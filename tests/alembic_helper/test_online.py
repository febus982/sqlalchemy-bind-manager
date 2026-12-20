"""
Online migrations, on every database engine (see `conftest.databases`).
"""

import asyncio

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

# A connection left to the garbage collector fails the test
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnraisableExceptionWarning"
)

BIND_SETS = {
    "sync": {"default": False},
    "async": {"default": True},
    "mixed": {"default": False, "other": True},
}


@pytest.mark.parametrize("binds", BIND_SETS.values(), ids=BIND_SETS.keys())
def test_upgrade_and_downgrade(make_manager, alembic_project, databases, binds):
    config = alembic_project(make_manager(binds))
    command.revision(config, message="init", autogenerate=True)

    command.upgrade(config, "head")
    for name in binds:
        assert databases.table_names(name) == {f"{name}_items"}

    command.downgrade(config, "base")
    for name in binds:
        assert databases.table_names(name) == set()


def test_engines_created_and_disposed(
    make_manager, alembic_project, databases, created_engines
):
    manager = make_manager(BIND_SETS["mixed"])
    config = alembic_project(manager)

    command.upgrade(config, "head")

    # Its own engine per bind, not the application's
    assert len(created_engines) == 2
    app_engines = [b.engine for b in manager.get_binds().values()]
    assert not any(e in app_engines for e in created_engines)
    # Disposed: each has a new, empty pool
    for engine in created_engines:
        pool = getattr(engine, "sync_engine", engine).pool
        assert pool.checkedin() == 0
    # Nothing left open on the server
    if databases.server:
        for name in BIND_SETS["mixed"]:
            assert databases.open_sessions(name) == 0


async def _query(engine) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def test_app_engine_used_before_and_after_running_loop(
    make_manager, alembic_project, databases
):
    """
    The application opened a connection in its event loop. Migrating from
    that loop must neither use nor close it, and the application's engine
    must still work afterwards.
    """
    manager = make_manager({"default": True})
    engine = manager.get_async_bind().engine
    config = alembic_project(manager)
    await _query(engine)

    command.revision(config, message="init", autogenerate=True)
    command.upgrade(config, "head")

    await _query(engine)
    assert databases.table_names("default") == {"default_items"}
    await engine.dispose()


async def test_app_engine_used_before_and_after_to_thread(
    make_manager, alembic_project, databases
):
    manager = make_manager({"default": True})
    engine = manager.get_async_bind().engine
    config = alembic_project(manager)
    await _query(engine)

    await asyncio.to_thread(command.revision, config, message="init", autogenerate=True)
    await asyncio.to_thread(command.upgrade, config, "head")

    await _query(engine)
    assert databases.table_names("default") == {"default_items"}
    await engine.dispose()


def test_app_engine_used_in_another_loop(make_manager, alembic_project, databases):
    """
    The application's pool holds a connection of an event loop that is not
    running while the migration runs: the command line case, after the
    application did some work in its own loop.
    """
    manager = make_manager({"default": True})
    engine = manager.get_async_bind().engine
    config = alembic_project(manager)
    app_loop = asyncio.new_event_loop()
    try:
        app_loop.run_until_complete(_query(engine))

        command.revision(config, message="init", autogenerate=True)
        command.upgrade(config, "head")

        app_loop.run_until_complete(_query(engine))
        assert databases.table_names("default") == {"default_items"}
        app_loop.run_until_complete(engine.dispose())
    finally:
        app_loop.close()


@pytest.mark.parametrize("binds", BIND_SETS.values(), ids=BIND_SETS.keys())
def test_twophase(make_manager, alembic_project, databases, binds):
    config = alembic_project(make_manager(binds))
    command.revision(config, message="init", autogenerate=True)
    config.attributes["kwargs"] = {"use_twophase": True}

    if databases.engine == "sqlite":
        # SQLite has no two-phase commit: reaching the dialect proves async
        # engines got past `AsyncConnection`, which has no `begin_twophase()`
        with pytest.raises(NotImplementedError):
            command.upgrade(config, "head")
    elif databases.engine == "mysql":
        # MySQL refuses DDL in an XA transaction, because DDL commits implicitly
        with pytest.raises(OperationalError, match="XAER_RMFAIL"):
            command.upgrade(config, "head")
    else:
        command.upgrade(config, "head")
        for name in binds:
            assert databases.table_names(name) == {f"{name}_items"}
