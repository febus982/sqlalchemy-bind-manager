#  Copyright (c) 2022 Federico Busetti <729029+febus982@users.noreply.github.com>
#
#  Permission is hereby granted, free of charge, to any person obtaining a
#  copy of this software and associated documentation files (the "Software"),
#  to deal in the Software without restriction, including without limitation
#  the rights to use, copy, modify, merge, publish, distribute, sublicense,
#  and/or sell copies of the Software, and to permit persons to whom the
#  Software is furnished to do so, subject to the following conditions:
#
#  The above copyright notice and this permission notice shall be included in
#  all copies or substantial portions of the Software.
#
#  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
#  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
#  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
#  THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
#  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
#  FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
#  DEALINGS IN THE SOFTWARE.

"""
Runs Alembic migrations for every bind of a `SQLAlchemyBindManager`.

Import this module only from an Alembic `env.py`: it imports Alembic,
which is not a dependency of this package.
"""

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any, Protocol, TypeVar, cast

from alembic import context
from sqlalchemy import URL, MetaData
from sqlalchemy.engine import Connection, Engine, Transaction, TwoPhaseTransaction
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.pool import StaticPool

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyBindManager
from sqlalchemy_bind_manager.exceptions import InvalidConfigError

__all__ = ["run_migrations"]

logger = logging.getLogger("alembic.env")

T = TypeVar("T")

# `context.configure()` arguments set by `run_migrations()` itself
_RESERVED_CONFIGURE_KWARGS = frozenset(
    {
        "connection",
        "url",
        "target_metadata",
        "upgrade_token",
        "downgrade_token",
        "output_buffer",
    }
)


def run_migrations(
    manager: SQLAlchemyBindManager,
    *,
    use_twophase: bool = False,
    **configure_kwargs: Any,
) -> None:
    """
    Runs the Alembic migrations of every bind of the manager, in online
    or offline (`--sql`) mode. Call it from `env.py`.

    Online, every bind gets a connection and a transaction; all of them
    are committed after every bind is migrated, or all rolled back.

    Offline, the SQL of each bind is written to `<bind name>.sql`,
    in the working directory.

    :param manager: the manager whose binds are migrated
    :param use_twophase: use two-phase transactions (online mode only)
    :param configure_kwargs: extra arguments for every `context.configure()` call
    :raises InvalidConfigError: if a bind name cannot be part of a Python
        function name, or a bind has no metadata
    :raises TypeError: if `configure_kwargs` has an argument this function sets
    """
    reserved = _RESERVED_CONFIGURE_KWARGS.intersection(configure_kwargs)
    if reserved:
        raise TypeError(f"run_migrations() sets {', '.join(sorted(reserved))} itself")

    metadata = manager.get_bind_mappers_metadata()
    for name in metadata:
        # The revision template creates `upgrade_<name>()` for each bind
        if not f"upgrade_{name}".isidentifier():
            raise InvalidConfigError(
                f"Bind `{name}` cannot be migrated with Alembic: "
                "use a name made of letters, digits and underscores"
            )
    # Read by script.py.mako, to generate the functions of each bind
    context.config.set_main_option("databases", ",".join(metadata))

    app_engines = {name: bind.engine for name, bind in manager.get_binds().items()}
    if context.is_offline_mode():
        _run_offline(app_engines, metadata, configure_kwargs)
        return

    has_async_binds = any(isinstance(e, AsyncEngine) for e in app_engines.values())
    # With a running loop in this thread (e.g. an async application calling
    # Alembic's API), async binds are migrated in another thread
    in_another_thread = has_async_binds and _event_loop_is_running()
    if in_another_thread:
        _check_in_memory_sqlite_can_change_thread(app_engines)

    engines: dict[str, Engine | AsyncEngine] = {}
    owned_engines = []
    for name, engine in app_engines.items():
        if _is_in_memory_sqlite(engine.url):
            # The database exists only in the application's connection
            engines[name] = engine
        else:
            # Its own engine and pool, so the migration never uses or closes
            # connections the application opened, maybe in another event loop
            engines[name] = manager._create_engine(name)
            owned_engines.append(engines[name])
    migration = _run_online(
        engines,
        owned_engines,
        metadata,
        use_twophase,
        configure_kwargs,
        in_event_loop=has_async_binds,
    )

    if not has_async_binds:
        # No event loop: Ctrl-C interrupts the migration at once, and it runs
        # in this thread, where in-memory SQLite has its database
        _run_without_event_loop(migration)
    elif in_another_thread:
        _run_in_thread(migration)
    else:
        asyncio.run(migration)


def _is_in_memory_sqlite(url: URL) -> bool:
    if url.get_backend_name() != "sqlite":
        return False
    return url.database in (None, "", ":memory:") or url.query.get("mode") == "memory"


def _run_offline(
    engines: Mapping[str, Engine | AsyncEngine],
    metadata: Mapping[str, MetaData],
    configure_kwargs: Mapping[str, Any],
) -> None:
    for name, engine in engines.items():
        file_name = f"{name}.sql"
        logger.info("Writing the SQL of bind %s to %s", name, file_name)
        with open(file_name, "w") as buffer:
            context.configure(
                **{
                    "literal_binds": True,
                    "dialect_opts": {"paramstyle": "named"},
                    **configure_kwargs,
                },
                url=engine.url,
                output_buffer=buffer,
                target_metadata=metadata[name],
                upgrade_token=f"{name}_upgrades",
                downgrade_token=f"{name}_downgrades",
            )
            with context.begin_transaction():
                context.run_migrations(engine_name=name)


class _BindConnection(Protocol):
    """A sync or async connection, used through its sync `Connection`."""

    async def call(self, fn: Callable[[Connection], T]) -> T: ...

    async def close(self) -> None: ...


class _SyncBindConnection:
    def __init__(self, connection: Connection):
        self._connection = connection

    async def call(self, fn: Callable[[Connection], T]) -> T:
        return fn(self._connection)

    async def close(self) -> None:
        self._connection.close()


class _AsyncBindConnection:
    def __init__(self, connection: AsyncConnection):
        self._connection = connection

    async def call(self, fn: Callable[[Connection], T]) -> T:
        return await self._connection.run_sync(fn)

    async def close(self) -> None:
        await self._connection.close()


async def _connect(engine: Engine | AsyncEngine) -> _BindConnection:
    if isinstance(engine, AsyncEngine):
        return _AsyncBindConnection(await engine.connect())
    return _SyncBindConnection(engine.connect())


@dataclass
class _OpenBind:
    name: str
    connection: _BindConnection
    transaction: Transaction | None = None
    committed: bool = False


def _migrate(
    connection: Connection,
    *,
    name: str,
    target_metadata: MetaData,
    configure_kwargs: Mapping[str, Any],
) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        upgrade_token=f"{name}_upgrades",
        downgrade_token=f"{name}_downgrades",
        **configure_kwargs,
    )
    context.run_migrations(engine_name=name)


async def _run_online(
    engines: Mapping[str, Engine | AsyncEngine],
    owned_engines: Sequence[Engine | AsyncEngine],
    metadata: Mapping[str, MetaData],
    use_twophase: bool,
    configure_kwargs: Mapping[str, Any],
    *,
    in_event_loop: bool,
) -> None:
    """
    :param in_event_loop: False when only sync binds are migrated, and the
        coroutine is run without an event loop
    """

    async def checkpoint() -> None:
        # Lets a pending cancellation (Ctrl-C under `asyncio.run()`) stop the
        # migration before its next step: sync calls never give it the chance
        if in_event_loop:
            await asyncio.sleep(0)

    def begin(connection: Connection) -> Transaction:
        return connection.begin_twophase() if use_twophase else connection.begin()

    opened: list[_OpenBind] = []
    commit_decided = False
    try:
        for name, engine in engines.items():
            bind = _OpenBind(name, await _connect(engine))
            opened.append(bind)
            bind.transaction = await bind.connection.call(begin)

        for bind in opened:
            await checkpoint()
            logger.info("Migrating bind %s", bind.name)
            await bind.connection.call(
                partial(
                    _migrate,
                    name=bind.name,
                    target_metadata=metadata[bind.name],
                    configure_kwargs=configure_kwargs,
                )
            )

        await checkpoint()
        if use_twophase:
            for bind in opened:
                twophase = cast(TwoPhaseTransaction, bind.transaction)
                await bind.connection.call(lambda _: twophase.prepare())
            commit_decided = True

        for bind in opened:
            transaction = cast(Transaction, bind.transaction)
            await bind.connection.call(lambda _: transaction.commit())
            bind.committed = True
    except BaseException:
        await _abort(opened, commit_decided=commit_decided)
        raise
    finally:
        await _close(opened, owned_engines)


async def _close(
    opened: Sequence[_OpenBind], owned_engines: Sequence[Engine | AsyncEngine]
) -> None:
    for bind in opened:
        await _cleanup(
            f"closing the connection of bind {bind.name}", bind.connection.close()
        )
    # Close the pooled connections in the event loop that opened them:
    # closing async connections at exit, outside the loop, fails.
    for engine in owned_engines:
        if isinstance(engine, AsyncEngine):
            await _cleanup(f"disposing the engine of {engine.url}", engine.dispose())
        else:
            await _cleanup(
                f"disposing the engine of {engine.url}", _call(engine.dispose)
            )


async def _abort(opened: Sequence[_OpenBind], *, commit_decided: bool) -> None:
    # With two-phase transactions, once all are prepared the decision is to
    # commit: a failure must leave the others prepared, not roll them back
    if commit_decided:
        _log_prepared_transactions(opened)
        return
    for bind in opened:
        await _rollback(bind)


async def _rollback(bind: _OpenBind) -> None:
    transaction = bind.transaction
    if transaction is None or bind.committed:
        return
    # A failed rollback must not hide the error that caused it
    await _cleanup(
        f"rolling back bind {bind.name}",
        bind.connection.call(lambda _: transaction.rollback()),
    )


def _log_prepared_transactions(opened: Sequence[_OpenBind]) -> None:
    for bind in opened:
        if not bind.committed:
            twophase = cast(TwoPhaseTransaction, bind.transaction)
            logger.error(
                "Bind %s: the prepared transaction %s was not committed. "
                "The other binds are committed: commit it on the database "
                "to complete the migration.",
                bind.name,
                twophase.xid,
            )


async def _call(fn: Callable[[], None]) -> None:
    fn()


async def _cleanup(action: str, step: Awaitable[Any]) -> None:
    """
    Runs a cleanup step, logging its failure: the next steps still run, and
    the error that caused the cleanup, if any, is the one raised.
    """
    try:
        await step
    except Exception:
        logger.warning("Failed %s", action, exc_info=True)


def _event_loop_is_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _run_without_event_loop(coroutine: Coroutine[Any, Any, None]) -> None:
    """
    Runs a migration of sync binds only: nothing in it is awaited for real,
    so it finishes without suspending, and needs no event loop.
    """
    try:
        coroutine.send(None)
    except StopIteration:
        return
    coroutine.close()
    raise RuntimeError("The migration suspended without an event loop")


def _check_in_memory_sqlite_can_change_thread(
    engines: Mapping[str, Engine | AsyncEngine],
) -> None:
    for name, engine in engines.items():
        if (
            isinstance(engine, Engine)
            and _is_in_memory_sqlite(engine.url)
            and not isinstance(engine.pool, StaticPool)
        ):
            raise InvalidConfigError(
                f"Bind `{name}` is an in-memory SQLite database, which this "
                "migration has to reach from another thread, because of the "
                "running event loop and the asynchronous binds. Use "
                "`poolclass=StaticPool` for it, so every thread uses the same "
                "connection, and the same database."
            )


def _run_in_thread(coroutine: Coroutine[Any, Any, None]) -> None:
    started = threading.Event()
    worker: dict[str, Any] = {}

    async def main() -> None:
        worker["loop"] = asyncio.get_running_loop()
        worker["task"] = asyncio.current_task()
        started.set()
        await coroutine

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(asyncio.run, main())
        try:
            future.result()
        except BaseException:
            if not future.done():
                # Interrupted while waiting (Ctrl-C): cancel the migration,
                # which rolls back, and wait for it when leaving this block
                started.wait()
                worker["loop"].call_soon_threadsafe(worker["task"].cancel)
            raise
