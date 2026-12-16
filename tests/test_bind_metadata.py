"""Mapping a class happens once per process, managers can be created many times."""

from dataclasses import dataclass

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, registry

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager._bind_manager import SQLAlchemyBind
from sqlalchemy_bind_manager.exceptions import InvalidConfigError


class Base(DeclarativeBase):
    pass


class DeclarativeItem(Base):
    __tablename__ = "declarative_items"

    item_id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(30))


@dataclass
class ImperativeItem:
    name: str
    item_id: int | None = None


mapper_registry = registry()
mapper_registry.map_imperatively(
    ImperativeItem,
    Table(
        "imperative_items",
        mapper_registry.metadata,
        Column("item_id", Integer, primary_key=True),
        Column("name", String(30)),
    ),
)

SYNC_CONFIG = SQLAlchemyConfig(engine_url="sqlite://")
ASYNC_CONFIG = SQLAlchemyConfig(engine_url="sqlite+aiosqlite://", async_engine=True)


async def _save_and_count(bind, model_class) -> int:
    if isinstance(bind, SQLAlchemyBind):
        bind.metadata.create_all(bind.engine)
        with bind.session_class() as session, session.begin():
            session.add(model_class(name="John"))
            session.flush()
            return len(session.scalars(select(model_class)).all())

    async with bind.engine.begin() as conn:
        await conn.run_sync(bind.metadata.create_all)
    async with bind.session_class() as session, session.begin():
        session.add(model_class(name="John"))
        await session.flush()
        return len((await session.scalars(select(model_class))).all())


@pytest.mark.parametrize("config", [SYNC_CONFIG, ASYNC_CONFIG], ids=["sync", "async"])
@pytest.mark.parametrize(
    ["model_class", "metadata", "table"],
    [
        (DeclarativeItem, Base.metadata, "declarative_items"),
        (ImperativeItem, mapper_registry.metadata, "imperative_items"),
    ],
    ids=["declarative", "imperative"],
)
async def test_models_work_with_consecutive_managers(
    config, model_class, metadata, table
):
    for _ in range(2):
        sa_manager = SQLAlchemyBindManager(config, metadata=metadata)

        assert table in sa_manager.get_bind_mappers_metadata()["default"].tables
        bind = sa_manager.get_binds()["default"]
        assert await _save_and_count(bind, model_class) == 1

        sa_manager.dispose_engines()


async def test_binds_can_share_the_same_models():
    sa_manager = SQLAlchemyBindManager(
        {"main": SYNC_CONFIG, "replica": ASYNC_CONFIG},
        metadata={"main": Base.metadata, "replica": Base.metadata},
    )

    for bind in sa_manager.get_binds().values():
        assert bind.metadata is Base.metadata
        assert await _save_and_count(bind, DeclarativeItem) == 1


def test_bind_without_metadata_has_working_sessions():
    sa_manager = SQLAlchemyBindManager(SYNC_CONFIG)

    assert sa_manager.get_sync_bind().metadata is None
    with sa_manager.get_session() as session, session.begin():
        assert session.scalar(select(1)) == 1


def test_reading_metadata_raises_if_a_bind_has_none():
    sa_manager = SQLAlchemyBindManager(
        {"main": SYNC_CONFIG, "reports": SYNC_CONFIG},
        metadata={"main": Base.metadata},
    )

    with pytest.raises(InvalidConfigError, match="`reports`"):
        sa_manager.get_bind_mappers_metadata()


def test_metadata_without_tables_is_accepted():
    metadata = MetaData()
    sa_manager = SQLAlchemyBindManager(SYNC_CONFIG, metadata=metadata)

    assert sa_manager.get_bind_mappers_metadata() == {"default": metadata}


def test_metadata_of_unconfigured_binds_is_ignored():
    sa_manager = SQLAlchemyBindManager({}, metadata={"default": Base.metadata})

    assert sa_manager.get_binds() == {}
    assert sa_manager.get_bind_mappers_metadata() == {}


@pytest.mark.parametrize("metadata", [Base, {"default": Base}, mapper_registry])
def test_invalid_metadata_raises_exception(metadata):
    with pytest.raises(InvalidConfigError, match="`default`"):
        SQLAlchemyBindManager(SYNC_CONFIG, metadata=metadata)
