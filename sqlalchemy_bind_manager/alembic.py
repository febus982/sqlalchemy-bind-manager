#  Copyright (c) 2026 Federico Busetti <729029+febus982@users.noreply.github.com>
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
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import Any, Protocol, TypeVar, cast

from alembic import context
from sqlalchemy import URL, MetaData
from sqlalchemy.engine import Connection, Engine, Transaction, TwoPhaseTransaction
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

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

    if context.is_offline_mode():
        engines = {name: bind.engine for name, bind in manager.get_binds().items()}
        _run_offline(engines, metadata, configure_kwargs)
        return

    engines = {}
    owned_engines = []
    for name, bind in manager.get_binds().items():
        if _is_in_memory_sqlite(bind.engine.url):
            # The database exists only in the application's connection
            engines[name] = bind.engine
        else:
            # Its own engine and pool, so the migration never uses or closes
            # connections the application opened, maybe in another event loop
            engines[name] = manager._create_engine(name)
            owned_engines.append(engines[name])
    _run_coroutine(
        _run_online(engines, owned_engines, metadata, use_twophase, configure_kwargs)
    )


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
) -> None:
    def begin(connection: Connection) -> Transaction:
        return connection.begin_twophase() if use_twophase else connection.begin()

    opened: list[_OpenBind] = []
    try:
        for name, engine in engines.items():
            bind = _OpenBind(name, await _connect(engine))
            opened.append(bind)
            bind.transaction = await bind.connection.call(begin)

        for bind in opened:
            logger.info("Migrating bind %s", bind.name)
            await bind.connection.call(
                partial(
                    _migrate,
                    name=bind.name,
                    target_metadata=metadata[bind.name],
                    configure_kwargs=configure_kwargs,
                )
            )

        if use_twophase:
            for bind in opened:
                twophase = cast(TwoPhaseTransaction, bind.transaction)
                await bind.connection.call(lambda _: twophase.prepare())

        for bind in opened:
            transaction = cast(Transaction, bind.transaction)
            await bind.connection.call(lambda _: transaction.commit())
    except BaseException:
        for bind in opened:
            await _rollback(bind)
        raise
    finally:
        for bind in opened:
            await bind.connection.close()
        # Close the pooled connections in the event loop that opened them:
        # closing async connections at exit, outside the loop, fails.
        for engine in owned_engines:
            if isinstance(engine, AsyncEngine):
                await engine.dispose()
            else:
                engine.dispose()


async def _rollback(bind: _OpenBind) -> None:
    transaction = bind.transaction
    if transaction is None:
        return
    # A failed rollback must not hide the error that caused it
    with suppress(Exception):
        await bind.connection.call(lambda _: transaction.rollback())


def _run_coroutine(coroutine: Any) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        loop_is_running = False
    else:
        loop_is_running = True

    if not loop_is_running:
        asyncio.run(coroutine)
        return
    # A loop is running in this thread (e.g. an async application calling
    # Alembic's API): run in another thread, with its own loop, and wait.
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, coroutine).result()
