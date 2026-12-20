import pytest
from alembic import command

# A connection left to the garbage collector fails the test
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnraisableExceptionWarning"
)


def test_offline_writes_one_file_per_bind(
    make_manager, alembic_project, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    config = alembic_project(make_manager({"default": False, "other": True}))
    command.revision(config, message="init", autogenerate=True)

    command.upgrade(config, "head", sql=True)

    default_sql = (tmp_path / "default.sql").read_text()
    other_sql = (tmp_path / "other.sql").read_text()
    assert "CREATE TABLE default_items" in default_sql
    assert "other_items" not in default_sql
    assert "CREATE TABLE other_items" in other_sql
    assert "default_items" not in other_sql


def test_offline_defaults(
    make_manager, alembic_project, tmp_path, monkeypatch, configure_spy
):
    monkeypatch.chdir(tmp_path)
    config = alembic_project(make_manager({"default": False}))

    command.upgrade(config, "head", sql=True)

    kwargs = configure_spy.call_args.kwargs
    assert kwargs["literal_binds"] is True
    assert kwargs["dialect_opts"] == {"paramstyle": "named"}


def test_offline_kwargs_override_defaults(
    make_manager, alembic_project, tmp_path, monkeypatch, configure_spy
):
    monkeypatch.chdir(tmp_path)
    config = alembic_project(
        make_manager({"default": False}),
        literal_binds=False,
        compare_type=False,
    )

    command.upgrade(config, "head", sql=True)

    kwargs = configure_spy.call_args.kwargs
    assert kwargs["literal_binds"] is False
    assert kwargs["compare_type"] is False
    assert kwargs["dialect_opts"] == {"paramstyle": "named"}
