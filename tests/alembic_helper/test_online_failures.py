"""
Failure paths, with fake connections: they need errors SQLite cannot produce
on demand, and two-phase commit, which SQLite does not support.
"""

import asyncio
from unittest import mock

import pytest
from alembic import command

from sqlalchemy_bind_manager import alembic as helper

# A connection left to the garbage collector fails the test
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnraisableExceptionWarning"
)


@pytest.fixture
def databases(sqlite_databases):
    return sqlite_databases


class MigrationError(Exception):
    pass


class FakeTransaction:
    def __init__(self, log: list, name: str, fail_rollback: bool):
        self._log = log
        self._name = name
        self._fail_rollback = fail_rollback

    def prepare(self):
        self._log.append((self._name, "prepare"))

    def commit(self):
        self._log.append((self._name, "commit"))

    def rollback(self):
        self._log.append((self._name, "rollback"))
        if self._fail_rollback:
            raise RuntimeError("rollback failed")


class FakeConnection:
    def __init__(self, log: list, name: str, fail_rollback: bool):
        self._log = log
        self._name = name
        self._fail_rollback = fail_rollback

    def begin(self):
        self._log.append((self._name, "begin"))
        return FakeTransaction(self._log, self._name, self._fail_rollback)

    def begin_twophase(self):
        self._log.append((self._name, "begin_twophase"))
        return FakeTransaction(self._log, self._name, self._fail_rollback)


class FakeBindConnection:
    def __init__(self, log: list, name: str, fail_rollback: bool):
        self._log = log
        self._name = name
        self._connection = FakeConnection(log, name, fail_rollback)

    async def call(self, fn):
        return fn(self._connection)

    async def close(self):
        self._log.append((self._name, "close"))


@pytest.fixture
def fake_run(make_manager, alembic_project):
    """
    Runs `upgrade` on a `default` and an `other` bind with fake connections,
    recording in `log` what happens on each bind.
    """

    def _run(
        log: list,
        *,
        fail_connect: str | None = None,
        fail_migration: str | None = None,
        fail_rollback: bool = False,
        **kwargs,
    ) -> None:
        manager = make_manager({"default": False, "other": True})
        names = {str(b.engine.url): name for name, b in manager.get_binds().items()}

        async def connect(engine):
            name = names[str(engine.url)]
            if name == fail_connect:
                raise ConnectionError(name)
            return FakeBindConnection(log, name, fail_rollback)

        def migrate(connection, *, name, target_metadata, configure_kwargs):
            if name == fail_migration:
                raise MigrationError(name)
            log.append((name, "migrate"))

        config = alembic_project(manager, **kwargs)
        with (
            mock.patch.object(helper, "_connect", connect),
            mock.patch.object(helper, "_migrate", migrate),
        ):
            command.upgrade(config, "head")

    return _run


def test_commit(fake_run):
    log: list = []

    fake_run(log)

    assert log == [
        ("default", "begin"),
        ("other", "begin"),
        ("default", "migrate"),
        ("other", "migrate"),
        ("default", "commit"),
        ("other", "commit"),
        ("default", "close"),
        ("other", "close"),
    ]


def test_twophase_prepares_then_commits(fake_run):
    log: list = []

    fake_run(log, use_twophase=True)

    assert log == [
        ("default", "begin_twophase"),
        ("other", "begin_twophase"),
        ("default", "migrate"),
        ("other", "migrate"),
        ("default", "prepare"),
        ("other", "prepare"),
        ("default", "commit"),
        ("other", "commit"),
        ("default", "close"),
        ("other", "close"),
    ]


def test_failure_rolls_back_all_and_closes(fake_run):
    log: list = []

    with pytest.raises(MigrationError, match="other"):
        fake_run(log, fail_migration="other")

    assert log == [
        ("default", "begin"),
        ("other", "begin"),
        ("default", "migrate"),
        ("default", "rollback"),
        ("other", "rollback"),
        ("default", "close"),
        ("other", "close"),
    ]


def test_connect_failure_closes_opened(fake_run):
    log: list = []

    with pytest.raises(ConnectionError, match="other"):
        fake_run(log, fail_connect="other")

    assert log == [
        ("default", "begin"),
        ("default", "rollback"),
        ("default", "close"),
    ]


def test_rollback_failure_keeps_original_error(fake_run):
    log: list = []

    with pytest.raises(MigrationError, match="default"):
        fake_run(log, fail_migration="default", fail_rollback=True)

    assert log == [
        ("default", "begin"),
        ("other", "begin"),
        ("default", "rollback"),
        ("other", "rollback"),
        ("default", "close"),
        ("other", "close"),
    ]


def test_configure_kwargs_reach_online_configure(
    make_manager, alembic_project, configure_spy
):
    config = alembic_project(
        make_manager({"default": False, "other": True}), compare_type=False
    )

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


@pytest.mark.parametrize("running_loop", [False, True])
async def test_errors_are_not_chained_to_the_event_loop_check(running_loop):
    async def fail():
        raise MigrationError()

    with pytest.raises(MigrationError) as exc_info:
        if running_loop:
            helper._run_coroutine(fail())
        else:
            await asyncio.to_thread(helper._run_coroutine, fail())

    assert exc_info.value.__context__ is None
