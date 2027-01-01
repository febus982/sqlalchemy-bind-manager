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

import atexit
import weakref
from collections.abc import Mapping, MutableMapping
from types import TracebackType
from typing import ClassVar, Self

from pydantic import BaseModel, ConfigDict
from sqlalchemy import MetaData, create_engine, event
from sqlalchemy.engine import Engine, ExceptionContext
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    NotInitializedBindError,
    UnsupportedBindError,
)

# In the `info` of a connection whose database reported an error
DATABASE_ERROR_KEY = "sqlalchemy_bind_manager.database_error"
# In the `info` of a connection whose database rolled back the transaction
ROLLED_BACK_KEY = "sqlalchemy_bind_manager.rolled_back"

_MYSQL_DEADLOCK = 1213


def _mark_connection(context: ExceptionContext) -> None:
    # A lost connection has no `info`, and its transaction can't be committed
    if context.connection is not None and not context.is_disconnect:
        info = context.connection.info
        info[DATABASE_ERROR_KEY] = True
        # MySQL rolls back the whole transaction, savepoints included, and then
        # accepts other statements: only the error tells that it is over
        if context.dialect.name in (
            "mysql",
            "mariadb",
        ) and context.original_exception.args[:1] == (_MYSQL_DEADLOCK,):
            info[ROLLED_BACK_KEY] = True


class SQLAlchemyConfig(BaseModel):
    """
    Configuration for engines
    """

    engine_url: str
    engine_options: dict | None = None
    session_options: dict | None = None
    async_engine: bool = False


class SQLAlchemyBind(BaseModel):
    """
    Synchronous bind, returned by ``SQLAlchemyBindManager.get_sync_bind()``
    """

    engine: Engine
    """The initialised SQLAlchemy ``Engine``"""

    session_class: sessionmaker[Session]
    """The session factory, a ``sessionmaker``"""

    metadata: MetaData | None = None
    """The ``MetaData`` provided to the manager for this bind, or ``None``"""

    model_config = ConfigDict(arbitrary_types_allowed=True)


class SQLAlchemyAsyncBind(BaseModel):
    """
    Asynchronous bind, returned by ``SQLAlchemyBindManager.get_async_bind()``
    """

    engine: AsyncEngine
    """The initialised SQLAlchemy ``AsyncEngine``"""

    session_class: async_sessionmaker[AsyncSession]
    """The session factory, an ``async_sessionmaker``"""

    metadata: MetaData | None = None
    """The ``MetaData`` provided to the manager for this bind, or ``None``"""

    model_config = ConfigDict(arbitrary_types_allowed=True)


DEFAULT_BIND_NAME = "default"


class SQLAlchemyBindManager:
    __binds: MutableMapping[str, SQLAlchemyBind | SQLAlchemyAsyncBind]
    __engine_configs: MutableMapping[str, SQLAlchemyConfig]
    _instances: ClassVar[weakref.WeakSet["SQLAlchemyBindManager"]] = weakref.WeakSet()

    def __init__(
        self,
        config: Mapping[str, SQLAlchemyConfig] | SQLAlchemyConfig,
        metadata: Mapping[str, MetaData] | MetaData | None = None,
    ) -> None:
        """
        :param config: The configuration of the default bind, or a mapping of
            configurations by bind name
        :param metadata: The metadata containing the tables of the application models,
            only needed to use `get_bind_mappers_metadata()`. Either the metadata of the
            default bind, or a mapping by bind name. Names without a matching
            configuration are ignored.
        :raises InvalidConfigError: if a configuration or metadata has the wrong type
        """
        self.__binds = {}
        self.__engine_configs = {}
        if metadata is None:
            metadata = {}
        elif not isinstance(metadata, Mapping):
            metadata = {DEFAULT_BIND_NAME: metadata}

        if isinstance(config, Mapping):
            for name, conf in config.items():
                self.__init_bind(name, conf, metadata.get(name))
        else:
            self.__init_bind(DEFAULT_BIND_NAME, config, metadata.get(DEFAULT_BIND_NAME))
        SQLAlchemyBindManager._instances.add(self)

    def _dispose_engines(self) -> None:
        """Dispose all engines synchronously.

        This method is safe to call from any context, including __del__
        and atexit handlers. For async engines, it uses the underlying
        sync_engine to perform synchronous disposal, which discards the pooled
        connections but can't close them, because closing them must be awaited.
        Use the manager as an async context manager to close them.
        """
        for bind in self.__binds.values():
            if isinstance(bind, SQLAlchemyAsyncBind):
                bind.engine.sync_engine.dispose()
            else:
                bind.engine.dispose()

    def __enter__(self) -> Self:
        """
        Disposes all engines when the block exits. The manager can be entered again,
        because the engines open new connections when they are used after disposal.

        :return: the manager
        :raises UnsupportedBindError: if any bind is asynchronous
        """
        async_binds = [
            f"`{name}`"
            for name, bind in self.__binds.items()
            if isinstance(bind, SQLAlchemyAsyncBind)
        ]
        if async_binds:
            raise UnsupportedBindError(
                "Asynchronous binds can't be closed synchronously: "
                f"{', '.join(async_binds)}. Use `async with` instead of `with`"
            )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._dispose_engines()

    async def __aenter__(self) -> Self:
        """
        Disposes all engines, of both kinds, when the block exits. The manager can be
        entered again, because the engines open new connections when they are used
        after disposal.

        :return: the manager
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        for bind in self.__binds.values():
            if isinstance(bind, SQLAlchemyAsyncBind):
                await bind.engine.dispose()
            else:
                bind.engine.dispose()

    def __del__(self) -> None:
        self._dispose_engines()

    def __init_bind(
        self, name: str, config: SQLAlchemyConfig, metadata: MetaData | None
    ):
        if not isinstance(config, SQLAlchemyConfig):
            raise InvalidConfigError(
                f"Config for bind `{name}` is not a SQLAlchemyConfig object"
            )
        if metadata is not None and not isinstance(metadata, MetaData):
            raise InvalidConfigError(
                f"Metadata for bind `{name}` is not a SQLAlchemy MetaData object"
            )

        engine_options: dict = config.engine_options or {}
        engine_options.setdefault("echo", False)
        self.__engine_configs[name] = config

        session_options: dict = config.session_options or {}
        session_options.setdefault("expire_on_commit", False)
        session_options.setdefault("autobegin", False)

        if config.async_engine:
            self.__binds[name] = self.__build_async_bind(
                engine_url=config.engine_url,
                engine_options=engine_options,
                session_options=session_options,
                metadata=metadata,
            )
        else:
            self.__binds[name] = self.__build_sync_bind(
                engine_url=config.engine_url,
                engine_options=engine_options,
                session_options=session_options,
                metadata=metadata,
            )

    def __build_sync_bind(
        self,
        engine_url: str,
        engine_options: dict,
        session_options: dict,
        metadata: MetaData | None,
    ) -> SQLAlchemyBind:
        engine = create_engine(engine_url, **engine_options)
        event.listen(engine, "handle_error", _mark_connection)
        return SQLAlchemyBind(
            engine=engine,
            session_class=sessionmaker(
                bind=engine,
                class_=Session,
                **session_options,
            ),
            metadata=metadata,
        )

    def __build_async_bind(
        self,
        engine_url: str,
        engine_options: dict,
        session_options: dict,
        metadata: MetaData | None,
    ) -> SQLAlchemyAsyncBind:
        engine = create_async_engine(engine_url, **engine_options)
        event.listen(engine.sync_engine, "handle_error", _mark_connection)
        return SQLAlchemyAsyncBind(
            engine=engine,
            session_class=async_sessionmaker(
                bind=engine,
                **session_options,
            ),
            metadata=metadata,
        )

    def get_bind_mappers_metadata(self) -> Mapping[str, MetaData]:
        """
        Returns the metadata of each bind, by name, in a format
        that can be used in Alembic configuration

        :returns: mappers metadata
        :raises InvalidConfigError: if a bind has been configured without metadata
        """
        mappers_metadata = {}
        for name, bind in self.__binds.items():
            if bind.metadata is None:
                raise InvalidConfigError(
                    f"Bind `{name}` has no metadata, "
                    "use the `metadata` argument of SQLAlchemyBindManager to provide it"
                )
            mappers_metadata[name] = bind.metadata
        return mappers_metadata

    def _get_bind(
        self, bind_name: str = DEFAULT_BIND_NAME
    ) -> SQLAlchemyBind | SQLAlchemyAsyncBind:
        """
        Returns a bind object by name.

        :param bind_name: A registered bind name
        :return: a bind object
        """
        try:
            return self.__binds[bind_name]
        except KeyError:
            raise NotInitializedBindError("Bind not initialized")

    def get_sync_bind(self, bind_name: str = DEFAULT_BIND_NAME) -> SQLAlchemyBind:
        """
        Returns a synchronous bind object by name.

        :param bind_name: A registered bind name
        :return: a synchronous bind object
        :raises NotInitializedBindError: if the bind does not exist
        :raises UnsupportedBindError: if the bind is asynchronous
        """
        bind = self._get_bind(bind_name)
        if not isinstance(bind, SQLAlchemyBind):
            raise UnsupportedBindError(
                f"Bind `{bind_name}` is not an instance of SQLAlchemyBind"
            )
        return bind

    def get_async_bind(self, bind_name: str = DEFAULT_BIND_NAME) -> SQLAlchemyAsyncBind:
        """
        Returns an asynchronous bind object by name.

        :param bind_name: A registered bind name
        :return: an asynchronous bind object
        :raises NotInitializedBindError: if the bind does not exist
        :raises UnsupportedBindError: if the bind is synchronous
        """
        bind = self._get_bind(bind_name)
        if not isinstance(bind, SQLAlchemyAsyncBind):
            raise UnsupportedBindError(
                f"Bind `{bind_name}` is not an instance of SQLAlchemyAsyncBind"
            )
        return bind

    def get_binds(self) -> Mapping[str, SQLAlchemyBind | SQLAlchemyAsyncBind]:
        """
        Returns all the registered bind objects.

        :returns: A mapping containing the registered binds
        """
        return self.__binds

    def _create_engine(self, bind_name: str) -> Engine | AsyncEngine:
        """
        Creates a new engine configured like the bind's engine, with its own
        pool. Event listeners registered on the bind's engine are not copied.
        The caller disposes it.

        :param bind_name: A registered bind name
        :return: A new `Engine`, or `AsyncEngine` for an asynchronous bind
        :raises KeyError: if the bind name is not configured
        """
        config = self.__engine_configs[bind_name]
        engine_options = dict(config.engine_options or {})
        if "pool" in engine_options:
            # A pool instance belongs to the bind's engine: build a new one
            # with the same configuration
            engine_options["pool"] = engine_options["pool"].recreate()
        if config.async_engine:
            return create_async_engine(config.engine_url, **engine_options)
        return create_engine(config.engine_url, **engine_options)

    def get_session(self, bind_name: str = DEFAULT_BIND_NAME) -> Session | AsyncSession:
        """
        Returns a plain SQLAlchemy session of the bind, outside any unit of
        work: the caller begins, commits and closes it. Prefer the
        `transaction()` of a unit of work, which does it for you.

        :param bind_name: A registered bind name
        :return: A new `Session`, or `AsyncSession` for an asynchronous bind
        :raises NotInitializedBindError: if the bind name is not configured
        """
        return self._get_bind(bind_name).session_class()


@atexit.register
def _cleanup_all_managers() -> None:
    """Cleanup handler that runs during interpreter shutdown.

    This ensures all SQLAlchemyBindManager instances have their engines
    disposed before the interpreter exits, even if __del__ hasn't been
    called yet due to reference cycles or other GC timing issues.
    """
    for manager in list(SQLAlchemyBindManager._instances):
        manager._dispose_engines()
