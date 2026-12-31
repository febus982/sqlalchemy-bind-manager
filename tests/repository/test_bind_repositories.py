import pytest
from sqlalchemy.exc import IntegrityError

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyBind
from sqlalchemy_bind_manager.exceptions import (
    TransactionAlreadyActiveError,
    UnsupportedBindError,
)


@pytest.fixture
def bind_repo(repository_class, model_class, sa_bind):
    return repository_class(model_class=model_class, bind=sa_bind)


async def stored_names(repository_class, model_class, transaction, sync_async_wrapper):
    async with transaction() as active_uow:
        models = await sync_async_wrapper(
            repository_class(uow=active_uow, model_class=model_class).find()
        )
        return sorted(model.name for model in models)


async def test_each_write_commits(
    bind_repo,
    repository_class,
    model_class,
    transaction,
    sync_async_wrapper,
    engine_events,
):
    model = await sync_async_wrapper(bind_repo.save(model_class(name="a")))
    assert model.model_id is not None
    await sync_async_wrapper(
        bind_repo.save_many([model_class(name="b"), model_class(name="c")])
    )
    assert engine_events == ["commit", "commit"]

    assert await stored_names(
        repository_class, model_class, transaction, sync_async_wrapper
    ) == ["a", "b", "c"]


# SQLAlchemy warns about the duplicate key before the database refuses it
@pytest.mark.filterwarnings("ignore:New instance")
async def test_failed_write_rolls_back(
    bind_repo, repository_class, model_class, transaction, sync_async_wrapper
):
    await sync_async_wrapper(bind_repo.save(model_class(model_id=1, name="a")))

    with pytest.raises(IntegrityError):
        await sync_async_wrapper(
            bind_repo.save_many(
                [model_class(model_id=2, name="b"), model_class(model_id=1, name="c")]
            )
        )

    assert await stored_names(
        repository_class, model_class, transaction, sync_async_wrapper
    ) == ["a"]


async def test_each_read_commits(
    bind_repo, model_class, sync_async_wrapper, engine_events
):
    model = await sync_async_wrapper(bind_repo.save(model_class(name="a")))
    engine_events.clear()

    await sync_async_wrapper(bind_repo.get(model.model_id))
    await sync_async_wrapper(bind_repo.get_many([model.model_id]))
    await sync_async_wrapper(bind_repo.find())
    await sync_async_wrapper(bind_repo.paginated_find(items_per_page=10))
    await sync_async_wrapper(bind_repo.cursor_paginated_find(items_per_page=10))

    # Read-only transactions are for units of work: a bind always commits
    assert engine_events == ["commit"] * 5


async def test_models_are_usable_across_calls(
    bind_repo, repository_class, model_class, transaction, sync_async_wrapper
):
    saved = await sync_async_wrapper(bind_repo.save(model_class(name="a")))
    other = await sync_async_wrapper(bind_repo.save(model_class(name="b")))

    loaded = await sync_async_wrapper(bind_repo.get(saved.model_id))
    assert loaded.name == "a"  # readable after its session is closed
    loaded.name = "renamed"
    await sync_async_wrapper(bind_repo.save(loaded))
    await sync_async_wrapper(bind_repo.delete(other))

    assert await stored_names(
        repository_class, model_class, transaction, sync_async_wrapper
    ) == ["renamed"]


def test_bind_of_the_wrong_kind_is_refused(
    repository_class, model_class, sa_bind, sa_manager
):
    other = (
        sa_manager.get_binds()["async"]
        if isinstance(sa_bind, SQLAlchemyBind)
        else sa_manager.get_binds()["sync"]
    )
    with pytest.raises(UnsupportedBindError):
        repository_class(model_class=model_class, bind=other)


async def test_subclass_with_model_and_bind(
    repository_class, model_class, sa_bind, sync_async_wrapper
):
    class ParentRepository(repository_class):
        _model = model_class

    repo = ParentRepository(bind=sa_bind)
    await sync_async_wrapper(repo.save(model_class(name="a")))
    assert [m.name for m in await sync_async_wrapper(repo.find())] == ["a"]


async def test_nested_blocks_of_one_repository_are_refused(
    bind_repo, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(bind_repo._use_session()):
        with pytest.raises(TransactionAlreadyActiveError):
            await sync_async_wrapper(bind_repo.find())
