"""
Failure paths, with fake connections: they need errors SQLite cannot produce
on demand, and two-phase commit, which SQLite does not support.
"""

import asyncio
import logging
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from unittest import mock

import pytest
from alembic import command
from sqlalchemy.ext.asyncio import AsyncEngine

from sqlalchemy_bind_manager import SQLAlchemyBindManager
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


@dataclass
class Failures:
    """Where the fakes fail: bind names, or None."""

    connect: str | None = None
    migration: str | None = None
    commit: str | None = None
    close: str | None = None
    rollback: bool = False


class FakeTransaction:
    def __init__(self, log: list, name: str, failures: Failures):
        self._log = log
        self._name = name
        self._failures = failures
        self.xid = f"xid-{name}"

    def prepare(self):
        self._log.append((self._name, "prepare"))

    def commit(self):
        if self._name == self._failures.commit:
            raise OSError(f"commit failed: {self._name}")
        self._log.append((self._name, "commit"))

    def rollback(self):
        self._log.append((self._name, "rollback"))
        if self._failures.rollback:
            raise RuntimeError("rollback failed")


class FakeConnection:
    def __init__(self, log: list, name: str, failures: Failures):
        self._log = log
        self._name = name
        self._failures = failures

    def begin(self):
        self._log.append((self._name, "begin"))
        return FakeTransaction(self._log, self._name, self._failures)

    def begin_twophase(self):
        self._log.append((self._name, "begin_twophase"))
        return FakeTransaction(self._log, self._name, self._failures)


class FakeBindConnection:
    def __init__(self, log: list, name: str, failures: Failures):
        self._log = log
        self._name = name
        self._failures = failures
        self._connection = FakeConnection(log, name, failures)

    async def call(self, fn):
        return fn(self._connection)

    async def close(self):
        self._log.append((self._name, "close"))
        if self._name == self._failures.close:
            raise OSError(f"close failed: {self._name}")


@pytest.fixture
def fake_run(make_manager, alembic_project):
    """
    Runs `upgrade` on a `default` and an `other` bind with fake connections,
    recording in `log` what happens on each bind. `on_migrate(name)` runs
    in place of each bind's migration.
    """

    def _run(
        log: list,
        *,
        failures: Failures | None = None,
        binds: dict[str, bool] | None = None,
        on_migrate=None,
        **kwargs,
    ) -> None:
        failures = failures or Failures()
        manager = make_manager(binds or {"default": False, "other": True})
        names = {str(b.engine.url): name for name, b in manager.get_binds().items()}

        async def connect(engine):
            name = names[str(engine.url)]
            if name == failures.connect:
                raise ConnectionError(name)
            return FakeBindConnection(log, name, failures)

        def migrate(connection, *, name, target_metadata, configure_kwargs):
            if name == failures.migration:
                raise MigrationError(name)
            if on_migrate:
                on_migrate(name)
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
        fake_run(log, failures=Failures(migration="other"))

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
        fake_run(log, failures=Failures(connect="other"))

    assert log == [
        ("default", "begin"),
        ("default", "rollback"),
        ("default", "close"),
    ]


def test_rollback_failure_keeps_original_error(fake_run):
    log: list = []

    with pytest.raises(MigrationError, match="default"):
        fake_run(log, failures=Failures(migration="default", rollback=True))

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


@pytest.mark.parametrize(
    "binds",
    [{"default": False}, {"default": False, "other": True}],
    ids=["no event loop", "event loop"],
)
@pytest.mark.parametrize("running_loop", [False, True])
async def test_errors_are_not_chained_to_the_event_loop_check(
    fake_run, binds, running_loop
):
    failures = Failures(migration="default")
    with pytest.raises(MigrationError) as exc_info:
        if running_loop:
            fake_run([], binds=binds, failures=failures)
        else:
            await asyncio.to_thread(fake_run, [], binds=binds, failures=failures)

    assert exc_info.value.__context__ is None


@pytest.fixture
def patch_dispose():
    """
    Replaces `dispose()` of the engines `run_migrations()` creates. Sync
    engines are patched one by one: a manager collected meanwhile still
    disposes its own. `AsyncEngine` has slots, so it is patched on the
    class, which managers never call: they dispose through `sync_engine`.
    Returns the mocks, by engine kind.
    """
    mocks: dict[str, mock.Mock] = {}
    original = SQLAlchemyBindManager._create_engine

    @contextmanager
    def _patch(sync_side_effect=None):
        def create(self, bind_name):
            engine = original(self, bind_name)
            if not isinstance(engine, AsyncEngine):
                mocks["sync"] = mock.Mock(side_effect=sync_side_effect)
                engine.dispose = mocks["sync"]
            return engine

        with (
            mock.patch.object(SQLAlchemyBindManager, "_create_engine", create),
            mock.patch.object(AsyncEngine, "dispose", autospec=True) as async_dispose,
        ):
            mocks["async"] = async_dispose
            yield

    _patch.mocks = mocks
    return _patch


def test_close_failure_closes_the_others_and_keeps_the_error(
    fake_run, patch_dispose, caplog
):
    log: list = []

    with patch_dispose(), pytest.raises(MigrationError):
        fake_run(log, failures=Failures(migration="other", close="default"))

    assert ("other", "close") in log
    assert patch_dispose.mocks["sync"].call_count == 1
    assert patch_dispose.mocks["async"].await_count == 1
    assert "close failed: default" in caplog.text


def test_dispose_failure_disposes_the_others(fake_run, patch_dispose, caplog):
    log: list = []

    with patch_dispose(sync_side_effect=OSError("dispose failed")):
        fake_run(log)

    assert patch_dispose.mocks["async"].await_count == 1
    assert "dispose failed" in caplog.text


def test_cleanup_failure_after_success_is_logged_not_raised(fake_run, caplog):
    log: list = []

    fake_run(log, failures=Failures(close="other"))

    assert ("default", "commit") in log
    assert ("other", "commit") in log
    assert "close failed: other" in caplog.text


def test_twophase_commit_failure_keeps_prepared_transactions(fake_run, caplog):
    log: list = []

    with caplog.at_level(logging.ERROR), pytest.raises(OSError, match="other"):
        fake_run(log, failures=Failures(commit="other"), use_twophase=True)

    # The decision to commit was taken: the others must not be rolled back
    assert not [entry for entry in log if entry[1] == "rollback"]
    assert ("default", "commit") in log
    assert "xid-other" in caplog.text


def test_commit_failure_rolls_back_the_rest(fake_run):
    log: list = []

    with pytest.raises(OSError, match="other"):
        fake_run(log, failures=Failures(commit="other"))

    assert ("default", "commit") in log
    assert ("other", "rollback") in log


def test_cancellation_stops_before_commit(fake_run):
    """Ctrl-C cancels the task of `asyncio.run()` while a bind migrates."""
    log: list = []

    def cancel(name):
        asyncio.current_task().cancel()

    with pytest.raises(asyncio.CancelledError):
        fake_run(log, on_migrate=cancel)

    assert not [entry for entry in log if entry[1] == "commit"]
    assert ("default", "rollback") in log
    assert ("other", "rollback") in log


def test_interrupt_without_event_loop_rolls_back(fake_run):
    """Only sync binds: no event loop, Ctrl-C raises in the migration."""
    log: list = []

    def interrupt(name):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        fake_run(log, binds={"default": False}, on_migrate=interrupt)

    assert log == [
        ("default", "begin"),
        ("default", "rollback"),
        ("default", "close"),
    ]


async def test_sync_binds_run_in_the_calling_thread(fake_run):
    log: list = []
    threads = []

    fake_run(
        log,
        binds={"default": False},
        on_migrate=lambda name: threads.append(threading.get_ident()),
    )

    assert threads == [threading.get_ident()]


def test_suspension_without_event_loop_is_an_error():
    async def suspends():
        await asyncio.sleep(0)

    with pytest.raises(RuntimeError, match="suspended"):
        helper._run_without_event_loop(suspends())


def test_interrupt_while_waiting_cancels_the_worker():
    """Ctrl-C reaches the waiting thread: the worker's migration is cancelled."""
    events = []

    async def migration():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    started = time.monotonic()
    with (
        mock.patch.object(Future, "result", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        helper._run_in_thread(migration())

    assert events == ["cancelled"]
    assert time.monotonic() - started < 10
