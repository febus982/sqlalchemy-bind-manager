"""
The documented script.py.mako, used by `alembic revision`.
"""

import importlib.util
import re
from pathlib import Path

import pytest
from alembic import command
from alembic.util import CommandError

# A connection left to the garbage collector fails the test
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnraisableExceptionWarning"
)


@pytest.fixture
def databases(sqlite_databases):
    return sqlite_databases


def _load(script) -> object:
    spec = importlib.util.spec_from_file_location("revision", script.path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plain_revision(make_manager, alembic_project):
    config = alembic_project(make_manager({"default": False, "other": True}))

    script = command.revision(config, message="empty")

    module = _load(script)
    for name in ("default", "other"):
        assert callable(getattr(module, f"upgrade_{name}"))
        assert callable(getattr(module, f"downgrade_{name}"))


def test_autogenerate_revision(make_manager, alembic_project):
    config = alembic_project(make_manager({"default": False, "other": True}))

    script = command.revision(config, message="init", autogenerate=True)

    source = open(script.path).read()
    upgrade_default = source.split("def upgrade_default")[1].split("\ndef ")[0]
    upgrade_other = source.split("def upgrade_other")[1].split("\ndef ")[0]
    assert "default_items" in upgrade_default
    assert "other_items" not in upgrade_default
    assert "other_items" in upgrade_other


def test_missing_revision_environment(make_manager, alembic_project):
    config = alembic_project(make_manager({"default": False}))
    config.remove_main_option("revision_environment")

    with pytest.raises(CommandError, match="Template rendering failed") as exc_info:
        command.revision(config, message="empty")

    # Alembic writes the template's own error to the file its message names
    traceback_file = re.search(r"see (\S+) for", str(exc_info.value)).group(1)
    assert "revision_environment = true" in Path(traceback_file).read_text()
