import pytest
from alembic import command

from sqlalchemy_bind_manager.exceptions import InvalidConfigError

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
