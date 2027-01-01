"""
The `alembic` command, in its own process, to check what happens at exit:
nothing must be logged, e.g. a `MissingGreenlet` error when pooled async
connections are closed outside their event loop.
"""

import json
import os
import subprocess
import sys

import pytest

# A connection left to the garbage collector fails the test
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnraisableExceptionWarning"
)

ENV_PY = """\
import json
import os

from alembic import context
from sqlalchemy import Column, Integer, MetaData, Table

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager.alembic import run_migrations

config = {}
metadata = {}
for name, (url, is_async) in json.loads(os.environ["TEST_BINDS"]).items():
    config[name] = SQLAlchemyConfig(engine_url=url, async_engine=is_async)
    metadata[name] = MetaData()
    Table(f"{name}_items", metadata[name], Column("id", Integer, primary_key=True))

run_migrations(SQLAlchemyBindManager(config=config, metadata=metadata))
"""

INI = """\
[alembic]
script_location = %(here)s/migrations
revision_environment = true
"""


@pytest.fixture
def run_alembic(tmp_path, databases):
    script_dir = tmp_path / "migrations"
    (script_dir / "versions").mkdir(parents=True)
    (script_dir / "env.py").write_text(ENV_PY)
    from .conftest import SCRIPT_TEMPLATE

    (script_dir / "script.py.mako").write_text(SCRIPT_TEMPLATE.read_text())
    (tmp_path / "alembic.ini").write_text(INI)
    binds = {
        "default": (databases.url("default", is_async=False), False),
        "other": (databases.url("other", is_async=True), True),
    }

    def _run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
            cwd=tmp_path,
            env={**os.environ, "TEST_BINDS": json.dumps(binds)},
            capture_output=True,
            text=True,
            timeout=120,
        )

    return _run


def test_nothing_logged_at_exit(run_alembic, databases):
    for args in (
        ["revision", "--autogenerate", "-m", "init"],
        ["upgrade", "head"],
        ["downgrade", "base"],
    ):
        result = run_alembic(*args)

        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr
        assert "Error" not in result.stderr
        assert "Exception" not in result.stderr

    if databases.server:
        assert databases.open_sessions("default") == 0
        assert databases.open_sessions("other") == 0
