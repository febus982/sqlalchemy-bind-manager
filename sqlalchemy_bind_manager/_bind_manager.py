#  Copyright (c) 2024 Federico Busetti <729029+febus982@users.noreply.github.com>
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
from typing import ClassVar

from pydantic import BaseModel, ConfigDict
from sqlalchemy import MetaData, create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.decl_api import DeclarativeMeta, registry

from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    NotInitializedBindError,
    UnsupportedBindError,
)


class SQLAlchemyConfig(BaseModel):
    """
    Configuration for engines
    """

    engine_url: str
    engine_options: dict | None = None
    session_options: dict | None = None
    async_engine: bool = False


class SQLAlchemyBind(BaseModel):
    engine: Engine
    declarative_base: DeclarativeMeta
    registry_mapper: registry
    session_class: sessionmaker[Session]

    model_config = ConfigDict(arbitrary_types_allowed=True)


class SQLAlchemyAsyncBind(BaseModel):
    engine: AsyncEngine
    declarative_base: DeclarativeMeta
    registry_mapper: registry
    session_class: async_sessionmaker[AsyncSession]

    model_config = ConfigDict(arbitrary_types_allowed=True)


DEFAULT_BIND_NAME = "default"


class SQLAlchemyBindManager:
    __binds: MutableMapping[str, SQLAlchemyBind | SQLAlchemyAsyncBind]
    _instances: ClassVar[weakref.WeakSet["SQLAlchemyBindManager"]] = weakref.WeakSet()

    def __init__(
        self,
        config: Mapping[str, SQLAlchemyConfig] | SQLAlchemyConfig,
    ) -> None:
        self.__binds = {}
        if isinstance(config, Mapping):
            for name, conf in config.items():
                self.__init_bind(name, conf)
        else:
            self.__init_bind(DEFAULT_BIND_NAME, config)
        SQLAlchemyBindManager._instances.add(self)

    def dispose_engines(self) -> None:
        """Dispose all engines synchronously.

        This method is safe to call from any context, including __del__
        and atexit handlers. For async engines, it uses the underlying
        sync_engine to perform synchronous disposal.
        """
        for bind in self.__binds.values():
            if isinstance(bind, SQLAlchemyAsyncBind):
                bind.engine.sync_engine.dispose()
            else:
                bind.engine.dispose()

    def __del__(self) -> None:
        self.dispose_engines()

    def __init_bind(self, name: str, config: SQLAlchemyConfig):
        if not isinstance(config, SQLAlchemyConfig):
            raise InvalidConfigError(
                f"Config for bind `{name}` is not a SQLAlchemyConfig object"
            )

        engine_options: dict = config.engine_options or {}
        engine_options.setdefault("echo", False)

        session_options: dict = config.session_options or {}
        session_options.setdefault("expire_on_commit", False)
        session_options.setdefault("autobegin", False)

        if config.async_engine:
            self.__binds[name] = self.__build_async_bind(
                engine_url=config.engine_url,
                engine_options=engine_options,
                session_options=session_options,
            )
        else:
            self.__binds[name] = self.__build_sync_bind(
                engine_url=config.engine_url,
                engine_options=engine_options,
                session_options=session_options,
            )

    def __build_sync_bind(
        self,
        engine_url: str,
        engine_options: dict,
        session_options: dict,
    ) -> SQLAlchemyBind:
        registry_mapper = registry()
        engine = create_engine(engine_url, **engine_options)
        return SQLAlchemyBind(
            engine=engine,
            registry_mapper=registry_mapper,
            session_class=sessionmaker(
                bind=engine,
                class_=Session,
                **session_options,
            ),
            declarative_base=registry_mapper.generate_base(),
        )

    def __build_async_bind(
        self,
        engine_url: str,
        engine_options: dict,
        session_options: dict,
    ) -> SQLAlchemyAsyncBind:
        registry_mapper = registry()
        engine = create_async_engine(engine_url, **engine_options)
        return SQLAlchemyAsyncBind(
            engine=engine,
            registry_mapper=registry_mapper,
            session_class=async_sessionmaker(
                bind=engine,
                **session_options,
            ),
            declarative_base=registry_mapper.generate_base(),
        )

    def get_bind_mappers_metadata(self) -> Mapping[str, MetaData]:
        """
        Returns the registered mappers metadata in a format
        that can be used in Alembic configuration

        :returns: mappers metadata
        """
        return {k: b.registry_mapper.metadata for k, b in self.__binds.items()}

    def __get_bind(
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
        bind = self.__get_bind(bind_name)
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
        bind = self.__get_bind(bind_name)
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

    def get_mapper(self, bind_name: str = DEFAULT_BIND_NAME) -> registry:
        """
        Returns the registered SQLAlchemy registry_mapper for the given bind name

        :param bind_name: A registered bind name
        :return: the registered registry_mapper
        """
        return self.__get_bind(bind_name).registry_mapper

    def get_session(self, bind_name: str = DEFAULT_BIND_NAME) -> Session | AsyncSession:
        """
        Returns a SQLAlchemy Session object, ready to be used either
        directly or as a context manager

        :param bind_name: A registered bind name
        :return: The SQLAlchemy Session object
        """
        return self.__get_bind(bind_name).session_class()


@atexit.register
def _cleanup_all_managers() -> None:
    """Cleanup handler that runs during interpreter shutdown.

    This ensures all SQLAlchemyBindManager instances have their engines
    disposed before the interpreter exits, even if __del__ hasn't been
    called yet due to reference cycles or other GC timing issues.
    """
    for manager in list(SQLAlchemyBindManager._instances):
        manager.dispose_engines()
