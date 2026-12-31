"""Runs the examples of the documentation, which mypy checks in tests/type_checks."""

# Modules, not their tests: pytest would collect imported test functions here
from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from tests.type_checks import (
    dependency_injection,
    relationship_docs,
    streaming_docs,
    testing_docs,
    user_guide_docs,
)
from tests.type_checks.testing_docs import books_uow  # noqa: F401 (a fixture)


async def test_dependency_injection_examples():
    await dependency_injection.test_unavailable_book_is_refused()


async def test_testing_page_examples(books_uow):  # noqa: F811
    await testing_docs.test_checkout_commits_and_confirms()
    await testing_docs.test_available_count_reads_only()
    await testing_docs.test_available_count()
    await testing_docs.test_find_available(books_uow)


async def test_streaming_examples(tmp_path):
    config = SQLAlchemyConfig(
        engine_url=f"sqlite+aiosqlite:///{tmp_path}/stream.db", async_engine=True
    )
    async with SQLAlchemyBindManager(config) as sa_manager:
        async with sa_manager.get_async_bind().engine.begin() as connection:
            await connection.run_sync(streaming_docs.Base.metadata.create_all)
        await streaming_docs.run_examples(sa_manager)
        assert sa_manager.get_async_bind().engine.pool.checkedout() == 0


async def test_relationship_examples(tmp_path):
    config = SQLAlchemyConfig(
        engine_url=f"sqlite+aiosqlite:///{tmp_path}/relationships.db",
        async_engine=True,
    )
    async with SQLAlchemyBindManager(config) as sa_manager:
        async with sa_manager.get_async_bind().engine.begin() as connection:
            await connection.run_sync(relationship_docs.Base.metadata.create_all)
        await relationship_docs.run_examples(sa_manager)


async def test_user_guide_examples(tmp_path):
    config = SQLAlchemyConfig(
        engine_url=f"sqlite+aiosqlite:///{tmp_path}/guide.db", async_engine=True
    )
    async with SQLAlchemyBindManager(config) as sa_manager:
        async with sa_manager.get_async_bind().engine.begin() as connection:
            await connection.run_sync(user_guide_docs.Base.metadata.create_all)
        done = await user_guide_docs.run_examples(sa_manager)

    assert done == ["transaction", "savepoint", "custom"]


async def test_cursor_page_examples(tmp_path):
    config = SQLAlchemyConfig(
        engine_url=f"sqlite+aiosqlite:///{tmp_path}/cursors.db", async_engine=True
    )
    async with SQLAlchemyBindManager(config) as sa_manager:
        async with sa_manager.get_async_bind().engine.begin() as connection:
            await connection.run_sync(user_guide_docs.Base.metadata.create_all)
        pages = await user_guide_docs.read_cursor_pages(sa_manager)
    assert pages == [["a", "b"], ["b"], ["a", "b"], ["a", "b", "b"], ["b", "b"]]
