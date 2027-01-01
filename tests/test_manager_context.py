import sqlite3

import pytest
from sqlalchemy import text

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager.exceptions import UnsupportedBindError


@pytest.fixture
def sync_config(tmp_path):
    return SQLAlchemyConfig(engine_url=f"sqlite:///{tmp_path}/sync.db")


@pytest.fixture
def async_config(tmp_path):
    return SQLAlchemyConfig(
        engine_url=f"sqlite+aiosqlite:///{tmp_path}/async.db",
        async_engine=True,
    )


def _use_sync_bind(sa_manager, bind_name="default"):
    """Runs a query, and returns the driver connection left in the pool."""
    with sa_manager.get_sync_bind(bind_name).engine.connect() as connection:
        connection.execute(text("SELECT 1"))
        return connection.connection.driver_connection


async def _use_async_bind(sa_manager, bind_name="default"):
    """Runs a query, and returns the driver connection left in the pool."""
    async with sa_manager.get_async_bind(bind_name).engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
        return (await connection.get_raw_connection()).driver_connection


def _assert_sync_closed(driver_connection):
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        driver_connection.execute("SELECT 1")


async def _assert_async_closed(driver_connection):
    with pytest.raises(ValueError, match=r"closed|no active connection"):
        await driver_connection.execute("SELECT 1")


def test_with_closes_connections_on_exit(sync_config):
    sa_manager = SQLAlchemyBindManager({"default": sync_config, "other": sync_config})

    with sa_manager as entered:
        assert entered is sa_manager
        connections = [_use_sync_bind(sa_manager, n) for n in ("default", "other")]
        for connection in connections:
            connection.execute("SELECT 1")

    for connection in connections:
        _assert_sync_closed(connection)


async def test_async_with_closes_connections_of_both_kinds(
    sync_config, async_config, caplog
):
    sa_manager = SQLAlchemyBindManager({"default": sync_config, "async": async_config})

    async with sa_manager as entered:
        assert entered is sa_manager
        sync_connection = _use_sync_bind(sa_manager)
        async_connection = await _use_async_bind(sa_manager, "async")

    _assert_sync_closed(sync_connection)
    await _assert_async_closed(async_connection)
    assert "Exception closing connection" not in caplog.text


def test_with_closes_connections_and_propagates_exceptions(sync_config):
    sa_manager = SQLAlchemyBindManager(sync_config)

    with pytest.raises(RuntimeError, match="from the block"):
        with sa_manager:
            connection = _use_sync_bind(sa_manager)
            raise RuntimeError("from the block")

    _assert_sync_closed(connection)


async def test_async_with_closes_connections_and_propagates_exceptions(async_config):
    sa_manager = SQLAlchemyBindManager(async_config)

    with pytest.raises(RuntimeError, match="from the block"):
        async with sa_manager:
            connection = await _use_async_bind(sa_manager)
            raise RuntimeError("from the block")

    await _assert_async_closed(connection)


def test_manager_can_be_entered_again(sync_config):
    sa_manager = SQLAlchemyBindManager(sync_config)

    for _ in range(2):
        with sa_manager:
            connection = _use_sync_bind(sa_manager)
        _assert_sync_closed(connection)


async def test_manager_can_be_entered_again_async(async_config):
    sa_manager = SQLAlchemyBindManager(async_config)

    for _ in range(2):
        async with sa_manager:
            connection = await _use_async_bind(sa_manager)
        await _assert_async_closed(connection)


@pytest.mark.parametrize("with_sync_bind", [True, False])
def test_with_refuses_async_binds(sync_config, async_config, with_sync_bind):
    config = {"async": async_config}
    if with_sync_bind:
        config["default"] = sync_config
    sa_manager = SQLAlchemyBindManager(config)
    entered = False

    with pytest.raises(UnsupportedBindError, match=r"`async`.*`async with`"):
        with sa_manager:
            entered = True

    assert not entered
