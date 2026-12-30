import re
import tomllib
from pathlib import Path

import pytest
from alembic import command

from sqlalchemy_bind_manager.exceptions import InvalidConfigError

REPO_ROOT = Path(__file__).parents[2]

# A connection left to the garbage collector fails the test
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnraisableExceptionWarning"
)


@pytest.fixture
def databases(sqlite_databases):
    return sqlite_databases


def test_invalid_bind_name(make_manager, alembic_project):
    config = alembic_project(make_manager({"read-replica": False}))

    with pytest.raises(InvalidConfigError, match="read-replica"):
        command.upgrade(config, "head")


def test_bind_name_starting_with_digit_is_accepted(make_manager, alembic_project):
    config = alembic_project(make_manager({"1db": False}))
    command.revision(config, message="init", autogenerate=True)

    command.upgrade(config, "head")


@pytest.mark.parametrize(
    "key",
    [
        "connection",
        "url",
        "target_metadata",
        "upgrade_token",
        "downgrade_token",
        "output_buffer",
    ],
)
def test_reserved_configure_kwargs(make_manager, alembic_project, key):
    config = alembic_project(make_manager({"default": False}), **{key: None})

    with pytest.raises(TypeError, match=key):
        command.upgrade(config, "head")


def test_oldest_supported_alembic_version_is_consistent():
    pyproject = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    dev_deps = pyproject["dependency-groups"]["dev"]
    alembic_specs = [dep for dep in dev_deps if dep.startswith("alembic>=")]
    assert len(alembic_specs) == 1
    pyproject_match = re.fullmatch(r"alembic>=(\d+\.\d+)", alembic_specs[0])
    assert pyproject_match is not None
    pyproject_floor = pyproject_match.group(1)

    py_minors = sorted(
        int(m.group(1))
        for classifier in pyproject["project"]["classifiers"]
        if (
            m := re.fullmatch(r"Programming Language :: Python :: 3\.(\d+)", classifier)
        )
    )
    expected_py_matrix = [f"3.{py_minors[0]}", f"3.{py_minors[-1]}"]

    alembic_doc = (REPO_ROOT / "docs" / "manager" / "alembic.md").read_text(
        encoding="utf-8"
    )
    doc_match = re.search(
        r"`run_migrations\(\)`\s+works with Alembic (\d+\.\d+) or later",
        alembic_doc,
    )
    assert doc_match is not None
    assert doc_match.group(1) == pyproject_floor

    workflow = (REPO_ROOT / ".github" / "workflows" / "python-tests.yml").read_text(
        encoding="utf-8"
    )
    job_match = re.search(
        r"test-oldest-alembic:(.*?)(?:\n  [a-zA-Z0-9_-]+:|\Z)",
        workflow,
        flags=re.DOTALL,
    )
    assert job_match is not None
    job_block = job_match.group(1)

    ci_alembic_match = re.search(
        r'OLDEST_ALEMBIC_VERSION:\s*"(\d+\.\d+)\.\d+"', job_block
    )
    assert ci_alembic_match is not None
    assert ci_alembic_match.group(1) == pyproject_floor

    ci_py_match = re.search(r"version:\s*\[([^\]]+)\]", job_block)
    assert ci_py_match is not None
    ci_py_versions = re.findall(r'"(3\.\d+)"', ci_py_match.group(1))
    assert ci_py_versions == expected_py_matrix
