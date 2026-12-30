"""
The tests of this package run on SQLite, PostgreSQL and MySQL. Database
servers run in containers started by testcontainers, once per test session.

Without Docker, the tests needing a server are skipped, except in CI
(the `CI` environment variable is set), where they fail.
"""

import os
import shutil
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from sqlalchemy import Column, Engine, Integer, MetaData, Table, create_engine, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.pool import AsyncAdaptedQueuePool

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig

# The tests use the documented template, so the docs cannot drift from what is tested
SCRIPT_TEMPLATE = (
    Path(__file__).parents[2] / "docs" / "manager" / "alembic" / "script.py.mako"
)

ENV_PY = """\
from alembic import context

from sqlalchemy_bind_manager.alembic import run_migrations

run_migrations(
    context.config.attributes["manager"],
    **context.config.attributes["kwargs"],
)
"""


@dataclass
class Server:
    """A database server, where each test creates its own databases."""

    sync_driver: str
    async_driver: str
    host: str
    port: int
    username: str
    password: str
    admin_database: str
    admin: Engine = field(init=False)

    def __post_init__(self):
        self.admin = create_engine(
            self.url(self.admin_database, is_async=False),
            isolation_level="AUTOCOMMIT",
        )

    def url(self, database: str, *, is_async: bool) -> str:
        driver = self.async_driver if is_async else self.sync_driver
        return (
            f"{driver}://{self.username}:{self.password}"
            f"@{self.host}:{self.port}/{database}"
        )

    def create_database(self, database: str) -> None:
        with self.admin.connect() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE {database}")

    def drop_database(self, database: str) -> None:
        with self.admin.connect() as conn:
            if self.sync_driver.startswith("postgresql"):
                conn.exec_driver_sql(f"DROP DATABASE {database} WITH (FORCE)")
            else:
                conn.exec_driver_sql(f"DROP DATABASE {database}")

    def open_sessions(self, database: str) -> int:
        if self.sync_driver.startswith("postgresql"):
            query = (
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = :db AND pid <> pg_backend_pid()"
            )
        else:
            query = (
                "SELECT count(*) FROM information_schema.PROCESSLIST "
                "WHERE DB = :db AND ID <> CONNECTION_ID()"
            )
        with self.admin.connect() as conn:
            return conn.execute(text(query), {"db": database}).scalar_one()


def _docker_or_skip(engine_name: str) -> None:
    try:
        import docker

        docker.from_env().ping()
    except Exception as e:
        if os.environ.get("CI"):
            pytest.fail(f"Docker is needed to test on {engine_name}: {e}")
        pytest.skip(f"Docker is not available to test on {engine_name}")


@pytest.fixture(scope="session")
def postgresql_server() -> Iterator[Server]:
    _docker_or_skip("PostgreSQL")
    from testcontainers.community.postgres import PostgresContainer

    # Prepared transactions are disabled by default: two-phase commit needs them
    container = PostgresContainer("postgres:17-alpine").with_command(
        "postgres -c max_prepared_transactions=10"
    )
    with container:
        server = Server(
            sync_driver="postgresql+psycopg",
            async_driver="postgresql+asyncpg",
            host=container.get_container_host_ip(),
            port=int(container.get_exposed_port(5432)),
            username=container.username,
            password=container.password,
            admin_database=container.dbname,
        )
        yield server
        server.admin.dispose()


@pytest.fixture(scope="session")
def mysql_server() -> Iterator[Server]:
    _docker_or_skip("MySQL")
    from testcontainers.community.mysql import MySqlContainer

    # root, to create a database per test
    with MySqlContainer("mysql:8.4", username="root") as container:
        server = Server(
            sync_driver="mysql+pymysql",
            async_driver="mysql+aiomysql",
            host=container.get_container_host_ip(),
            port=int(container.get_exposed_port(3306)),
            username=container.username,
            password=container.password,
            admin_database="mysql",
        )
        yield server
        server.admin.dispose()


class Databases:
    """
    The databases of one test, one per bind name, created on first use.
    `server` is None for SQLite, which uses files in the test directory.
    """

    def __init__(self, engine: str, server: Server | None, tmp_path: Path):
        self.engine = engine
        self.server = server
        self._tmp_path = tmp_path
        self._names: dict[str, str] = {}

    def _database(self, bind_name: str) -> str:
        if bind_name not in self._names:
            self._names[bind_name] = f"t_{uuid4().hex}"
            if self.server:
                self.server.create_database(self._names[bind_name])
        return self._names[bind_name]

    def url(self, bind_name: str, *, is_async: bool) -> str:
        database = self._database(bind_name)
        if self.server:
            return self.server.url(database, is_async=is_async)
        driver = "sqlite+aiosqlite" if is_async else "sqlite"
        return f"{driver}:///{self._tmp_path / database}.db"

    def table_names(self, bind_name: str) -> set[str]:
        engine = create_engine(self.url(bind_name, is_async=False))
        try:
            return set(sa_inspect(engine).get_table_names()) - {"alembic_version"}
        finally:
            engine.dispose()

    def open_sessions(self, bind_name: str) -> int:
        """
        Sessions the server still has on the bind's database. A closed
        connection can take a moment to leave the list, so this waits
        up to 5 seconds for it to reach 0.
        """
        assert self.server is not None
        database = self._database(bind_name)
        deadline = time.monotonic() + 5
        while (count := self.server.open_sessions(database)) and (
            time.monotonic() < deadline
        ):
            time.sleep(0.1)
        return count

    def drop_all(self) -> None:
        if self.server:
            for database in self._names.values():
                self.server.drop_database(database)


ENGINES = [
    "sqlite",
    pytest.param("postgresql", marks=pytest.mark.xdist_group("postgresql")),
    pytest.param("mysql", marks=pytest.mark.xdist_group("mysql")),
]


@pytest.fixture(params=ENGINES)
def databases(request, tmp_path) -> Iterator[Databases]:
    """
    Parametrises a test over every database engine. Modules that do not
    depend on the engine override this fixture with `sqlite_databases`.
    """
    server = None
    if request.param != "sqlite":
        server = request.getfixturevalue(f"{request.param}_server")
    dbs = Databases(request.param, server, tmp_path)
    yield dbs
    dbs.drop_all()


@pytest.fixture
def sqlite_databases(tmp_path) -> Databases:
    return Databases("sqlite", None, tmp_path)


@pytest.fixture
def make_manager(databases) -> Iterator[Callable[..., SQLAlchemyBindManager]]:
    """
    Builds a manager from `{bind_name: is_async}`, with a database per bind
    and one `<bind_name>_items` table in each bind's metadata.

    Tests that use an asynchronous engine of the manager dispose it
    themselves, in their event loop.
    """
    managers = []

    def _make(binds: dict[str, bool]) -> SQLAlchemyBindManager:
        config = {}
        metadata = {}
        for name, is_async in binds.items():
            config[name] = SQLAlchemyConfig(
                engine_url=databases.url(name, is_async=is_async),
                # The default pool, but for SQLite files only since SQLAlchemy 2.0.38
                engine_options={"poolclass": AsyncAdaptedQueuePool} if is_async else {},
                async_engine=is_async,
            )
            metadata[name] = MetaData()
            Table(
                f"{name}_items",
                metadata[name],
                Column("id", Integer, primary_key=True),
            )
        manager = SQLAlchemyBindManager(config=config, metadata=metadata)
        managers.append(manager)
        return manager

    yield _make
    for manager in managers:
        # Synchronous disposal: closes sync connections, drops async ones
        manager._dispose_engines()


@pytest.fixture
def alembic_project(tmp_path) -> Callable[..., Config]:
    """
    Creates an Alembic project whose env.py calls `run_migrations()`
    with the manager and keyword arguments stored in the config.
    """

    def _make(manager: SQLAlchemyBindManager, **kwargs) -> Config:
        script_dir = tmp_path / "migrations"
        (script_dir / "versions").mkdir(parents=True)
        (script_dir / "env.py").write_text(ENV_PY)
        shutil.copy(SCRIPT_TEMPLATE, script_dir / "script.py.mako")

        config = Config()
        config.set_main_option("script_location", str(script_dir))
        config.set_main_option("revision_environment", "true")
        config.attributes["manager"] = manager
        config.attributes["kwargs"] = kwargs
        return config

    return _make


@pytest.fixture
def configure_spy():
    """Records the keyword arguments of every `context.configure()` call."""
    with mock.patch.object(
        EnvironmentContext,
        "configure",
        autospec=True,
        side_effect=EnvironmentContext.configure,
    ) as spy:
        yield spy


@pytest.fixture
def created_engines():
    """Records the engines `run_migrations()` creates."""
    engines = []
    original = SQLAlchemyBindManager._create_engine

    def create(self, bind_name):
        engine = original(self, bind_name)
        engines.append(engine)
        return engine

    with mock.patch.object(SQLAlchemyBindManager, "_create_engine", create):
        yield engines
