from unittest.mock import patch

import pytest
from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.pool import AsyncAdaptedQueuePool, QueuePool

from sqlalchemy_bind_manager import (
    SQLAlchemyBindManager,
    SQLAlchemyConfig,
)
from sqlalchemy_bind_manager._bind_manager import (
    SQLAlchemyAsyncBind,
    SQLAlchemyBind,
)
from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    NotInitializedBindError,
    UnsupportedBindError,
)


@pytest.mark.parametrize(
    "supplied_config",
    [
        {"bind_name": "Invalid Config"},
        {
            "valid": SQLAlchemyConfig(
                engine_url="sqlite://",
                engine_options=dict(connect_args={"check_same_thread": False}),
                session_options=dict(expire_on_commit=False),
            ),
            "invalid": "Invalid Config",
        },
        "Invalid single config",
    ],
)
def test_invalid_config_raises_exception(supplied_config):
    # We consciously ignore the type to supply an invalid config
    with pytest.raises(InvalidConfigError):
        SQLAlchemyBindManager(supplied_config)  # type: ignore


def test_initialised_bind_raises_error(single_config):
    sa_manager = SQLAlchemyBindManager(single_config)
    with pytest.raises(NotInitializedBindError):
        sa_manager.get_session("uninitialised bind")


def test_single_config_creates_default_bind(single_config):
    sa_manager = SQLAlchemyBindManager(single_config)

    assert len(sa_manager.get_binds()) == 1

    default_bind = sa_manager.get_sync_bind()
    assert default_bind is not None
    assert isinstance(sa_manager.get_session(), Session)
    assert sa_manager.get_session().get_bind() == default_bind.engine


def test_multiple_binds(multiple_config):
    metadata = {"default": MetaData(), "async": MetaData()}
    sa_manager = SQLAlchemyBindManager(multiple_config, metadata=metadata)
    assert len(sa_manager.get_binds()) == 2

    mappers_metadata = sa_manager.get_bind_mappers_metadata()
    assert len(mappers_metadata) == 2
    for key in ["default", "async"]:
        assert mappers_metadata[key] is metadata[key]
        assert sa_manager.get_binds()[key].metadata is metadata[key]

    default_bind = sa_manager.get_sync_bind()
    assert default_bind is not None
    assert isinstance(sa_manager.get_session(), Session)

    async_bind = sa_manager.get_async_bind("async")
    assert async_bind is not None
    assert isinstance(sa_manager.get_session("async"), AsyncSession)


@pytest.mark.parametrize(
    ["accessor", "async_engine", "bind_class"],
    [
        ("get_sync_bind", False, SQLAlchemyBind),
        ("get_async_bind", True, SQLAlchemyAsyncBind),
    ],
)
def test_typed_accessors_return_default_bind(accessor, async_engine, bind_class):
    driver = "sqlite+aiosqlite" if async_engine else "sqlite"
    sa_manager = SQLAlchemyBindManager(
        SQLAlchemyConfig(engine_url=f"{driver}://", async_engine=async_engine)
    )

    bind = getattr(sa_manager, accessor)()

    assert isinstance(bind, bind_class)
    assert bind is sa_manager.get_binds()["default"]


@pytest.mark.parametrize(
    ["accessor", "bind_name"],
    [("get_sync_bind", "sync"), ("get_async_bind", "async")],
)
def test_typed_accessors_return_named_bind(sa_manager, accessor, bind_name):
    assert getattr(sa_manager, accessor)(bind_name) is sa_manager.get_binds()[bind_name]


@pytest.mark.parametrize(
    ["accessor", "wrong_bind"],
    [("get_sync_bind", "async"), ("get_async_bind", "sync")],
)
def test_typed_accessors_refuse_the_other_kind(sa_manager, accessor, wrong_bind):
    with pytest.raises(UnsupportedBindError, match=f"`{wrong_bind}`"):
        getattr(sa_manager, accessor)(wrong_bind)


@pytest.mark.parametrize("accessor", ["get_sync_bind", "get_async_bind"])
def test_typed_accessors_raise_on_unknown_bind(sa_manager, accessor):
    with pytest.raises(NotInitializedBindError):
        getattr(sa_manager, accessor)("unknown")


def test_engine_is_disposed_on_cleanup(multiple_config):
    """Test that engines are disposed synchronously during garbage collection.

    This test verifies that both sync and async engines are properly disposed
    using synchronous disposal (sync_engine.dispose() for async engines).
    """
    sa_manager = SQLAlchemyBindManager(multiple_config)
    sync_engine = sa_manager.get_sync_bind("default").engine
    async_engine = sa_manager.get_async_bind("async").engine

    original_sync_dispose = sync_engine.dispose
    # For async engines, we now use sync_engine.dispose() for safe cleanup
    original_async_sync_dispose = async_engine.sync_engine.dispose

    with (
        patch.object(
            sync_engine,
            "dispose",
            wraps=original_sync_dispose,
        ) as mocked_dispose,
        patch.object(
            async_engine.sync_engine,
            "dispose",
            wraps=original_async_sync_dispose,
        ) as mocked_async_sync_dispose,
    ):
        sa_manager = None

    mocked_dispose.assert_called_once()
    mocked_async_sync_dispose.assert_called_once()


def test_atexit_cleanup_disposes_all_managers(multiple_config):
    """Test that the atexit handler disposes all tracked manager instances."""
    from sqlalchemy_bind_manager._bind_manager import _cleanup_all_managers

    sa_manager = SQLAlchemyBindManager(multiple_config)

    with patch.object(
        sa_manager,
        "_dispose_engines",
    ) as mocked_dispose_engines:
        _cleanup_all_managers()

    mocked_dispose_engines.assert_called_once()


@pytest.mark.parametrize("async_engine", [False, True])
def test_create_engine_builds_a_new_engine_like_the_binds(tmp_path, async_engine):
    driver = "sqlite+aiosqlite" if async_engine else "sqlite"
    poolclass = AsyncAdaptedQueuePool if async_engine else QueuePool
    sa_manager = SQLAlchemyBindManager(
        config=SQLAlchemyConfig(
            engine_url=f"{driver}:///{tmp_path}/db.sqlite",
            # The default pool for files only since SQLAlchemy 2.0.38
            engine_options={"poolclass": poolclass, "pool_size": 3, "echo": True},
            async_engine=async_engine,
        )
    )
    bind_engine = sa_manager.get_binds()["default"].engine

    engine = sa_manager._create_engine("default")

    assert engine is not bind_engine
    assert type(engine) is type(bind_engine)
    assert engine.url == bind_engine.url
    assert engine.echo is True
    sync_engine = getattr(engine, "sync_engine", engine)
    assert sync_engine.pool is not getattr(bind_engine, "sync_engine", bind_engine).pool
    assert sync_engine.pool.size() == 3
    sync_engine.dispose()


def test_create_engine_raises_on_unknown_bind(single_config):
    with pytest.raises(KeyError):
        SQLAlchemyBindManager(config=single_config)._create_engine("unknown")


def test_create_engine_does_not_share_a_pool_instance(tmp_path):
    path = tmp_path / "db.sqlite"
    import sqlite3

    pool = QueuePool(lambda: sqlite3.connect(path), pool_size=2)
    sa_manager = SQLAlchemyBindManager(
        config=SQLAlchemyConfig(
            engine_url=f"sqlite:///{path}", engine_options={"pool": pool}
        )
    )

    engine = sa_manager._create_engine("default")

    assert engine.pool is not pool
    assert type(engine.pool) is QueuePool
    assert engine.pool.size() == 2
    engine.dispose()
    sa_manager.get_sync_bind().engine.dispose()
