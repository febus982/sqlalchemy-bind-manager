import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

BIND_SETS = {
    "sync": {"default": False},
    "async": {"default": True},
    "mixed": {"default": False, "other": True},
}


def _tables(tmp_path, name: str) -> set[str]:
    engine = create_engine(f"sqlite:///{tmp_path / name}.db")
    try:
        return set(inspect(engine).get_table_names()) - {"alembic_version"}
    finally:
        engine.dispose()


@pytest.mark.parametrize("binds", BIND_SETS.values(), ids=BIND_SETS.keys())
def test_upgrade_and_downgrade(make_manager, alembic_project, tmp_path, binds):
    config = alembic_project(make_manager(binds))
    command.revision(config, message="init", autogenerate=True)

    command.upgrade(config, "head")
    for name in binds:
        assert _tables(tmp_path, name) == {f"{name}_items"}

    command.downgrade(config, "base")
    for name in binds:
        assert _tables(tmp_path, name) == set()


async def test_running_loop(make_manager, alembic_project, tmp_path):
    config = alembic_project(make_manager(BIND_SETS["mixed"]))
    command.revision(config, message="init", autogenerate=True)

    command.upgrade(config, "head")

    assert _tables(tmp_path, "default") == {"default_items"}
    assert _tables(tmp_path, "other") == {"other_items"}


def test_configure_kwargs_reach_online_configure(
    make_manager, alembic_project, configure_spy
):
    config = alembic_project(make_manager(BIND_SETS["mixed"]), compare_type=False)

    command.upgrade(config, "head")

    calls = configure_spy.call_args_list
    assert [c.kwargs["upgrade_token"] for c in calls] == [
        "default_upgrades",
        "other_upgrades",
    ]
    assert [c.kwargs["downgrade_token"] for c in calls] == [
        "default_downgrades",
        "other_downgrades",
    ]
    assert all(c.kwargs["compare_type"] is False for c in calls)


def test_async_engines_disposed(make_manager, alembic_project):
    manager = make_manager(BIND_SETS["mixed"])
    config = alembic_project(manager)

    command.upgrade(config, "head")

    # A disposed engine has a new, empty pool
    async_engine = manager.get_async_bind("other").engine
    assert async_engine.sync_engine.pool.checkedin() == 0


def test_twophase_on_async_engine_uses_the_sync_connection(
    make_manager, alembic_project
):
    # SQLite has no two-phase commit: reaching the dialect proves the async
    # engine got past `AsyncConnection`, which has no `begin_twophase()`
    config = alembic_project(make_manager({"default": True}), use_twophase=True)

    with pytest.raises(NotImplementedError):
        command.upgrade(config, "head")
