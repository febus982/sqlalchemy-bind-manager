import pytest
from sqlalchemy import event, inspect
from sqlalchemy.exc import IntegrityError, InvalidRequestError

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager.exceptions import (
    ModelNotFoundError,
    ReadOnlyTransactionError,
)


async def test_writes_flush(
    repository_class, model_class, transaction, sync_async_wrapper
):
    models = [model_class(name=name) for name in "abc"]

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)

        await sync_async_wrapper(repo.save(models[0]))
        assert models[0].model_id is not None
        await sync_async_wrapper(repo.save_many(models[1:]))
        assert all(model.model_id is not None for model in models)

        await sync_async_wrapper(repo.delete(models[0]))
        assert inspect(models[0]).deleted
        await sync_async_wrapper(repo.delete_many(models[1:]))
        assert all(inspect(model).deleted for model in models)


# SQLAlchemy warns about the duplicate key before the database refuses it
@pytest.mark.filterwarnings("ignore:New instance")
async def test_integrity_error_raises_at_the_call(
    repository_class,
    model_class,
    transaction,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(repo.save(model_class(model_id=1, name="first")))
        with pytest.raises(IntegrityError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                await sync_async_wrapper(
                    repo.save(model_class(model_id=1, name="second"))
                )
                pytest.fail("save() did not raise")

    async with transaction() as active_uow:
        models = await sync_async_wrapper(
            repository_class(uow=active_uow, model_class=model_class).find()
        )
        assert [model.name for model in models] == ["first"]


async def test_methods_never_end_the_transaction(
    repository_class, model_class, sa_bind, transaction, sync_async_wrapper
):
    engine = (
        sa_bind.engine.sync_engine
        if isinstance(sa_bind, SQLAlchemyAsyncBind)
        else sa_bind.engine
    )
    events = []
    event.listen(engine, "commit", lambda connection: events.append("commit"))
    event.listen(engine, "rollback", lambda connection: events.append("rollback"))
    models = [model_class(name=name) for name in "abc"]

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(repo.save(models[0]))
        await sync_async_wrapper(repo.save_many(models[1:]))
        await sync_async_wrapper(repo.get(models[0].model_id))
        await sync_async_wrapper(repo.get_many([models[0].model_id]))
        await sync_async_wrapper(repo.find())
        await sync_async_wrapper(repo.paginated_find(items_per_page=10))
        await sync_async_wrapper(repo.cursor_paginated_find(items_per_page=10))
        await sync_async_wrapper(repo.delete(models[0]))
        await sync_async_wrapper(repo.delete_many(models[1:]))
        assert events == []

    assert events == ["commit"]


@pytest.mark.parametrize("repositories", [1, 2])
async def test_operations_are_atomic(
    repository_class, model_class, transaction, sync_async_wrapper, repositories
):
    with pytest.raises(ValueError, match="boom"):
        async with transaction() as active_uow:
            for _ in range(repositories):
                repo = repository_class(uow=active_uow, model_class=model_class)
                await sync_async_wrapper(repo.save(model_class(name="a")))
            raise ValueError("boom")

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        assert await sync_async_wrapper(repo.find()) == []


async def test_same_transaction_returns_the_same_model(
    repository_class, model_class, transaction, sync_async_wrapper
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(repo.save(model_class(model_id=1)))

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        model = await sync_async_wrapper(repo.get(1))
        assert await sync_async_wrapper(repo.get(1)) is model

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        assert await sync_async_wrapper(repo.get(1)) is not model


async def test_changes_of_loaded_models_are_stored_without_save(
    repository_class, model_class, transaction, sync_async_wrapper
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(
            repo.save_many(model_class(model_id=id_, name="old") for id_ in (1, 2))
        )

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        saved = await sync_async_wrapper(repo.get(1))
        not_saved = await sync_async_wrapper(repo.get(2))
        saved.name = "saved"
        not_saved.name = "not saved"
        await sync_async_wrapper(repo.save(saved))

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        assert (await sync_async_wrapper(repo.get(1))).name == "saved"
        assert (await sync_async_wrapper(repo.get(2))).name == "not saved"


async def test_detached_model_is_refused_if_its_row_is_loaded(
    repository_class, model_class, transaction, sync_async_wrapper
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        detached = await sync_async_wrapper(repo.save(model_class(model_id=1)))

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        # Kept in a variable: the session only holds a weak reference to it
        loaded = await sync_async_wrapper(repo.get(1))
        assert loaded is not detached
        with pytest.raises(InvalidRequestError, match="another instance with key"):
            await sync_async_wrapper(repo.save(detached))


async def test_detached_model_is_saved_and_deleted(
    repository_class, model_class, transaction, sync_async_wrapper
):
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(
            repo.save_many(model_class(model_id=id_, name="old") for id_ in (1, 2))
        )

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        model = await sync_async_wrapper(repo.get(1))
        not_saved = await sync_async_wrapper(repo.get(2))

    model.name = "new"
    not_saved.name = "new"
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(repo.save(model))

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        saved = await sync_async_wrapper(repo.get(1))
        assert saved is not model
        assert saved.name == "new"
        assert (await sync_async_wrapper(repo.get(2))).name == "old"

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(repo.delete(saved))

    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        with pytest.raises(ModelNotFoundError):
            await sync_async_wrapper(repo.get(1))


async def test_read_only_refuses_writes(
    repository_class, model_class, transaction, sync_async_wrapper
):
    with pytest.raises(ReadOnlyTransactionError):
        async with transaction(read_only=True) as active_uow:
            repo = repository_class(uow=active_uow, model_class=model_class)
            await sync_async_wrapper(repo.save(model_class(name="a")))
            pytest.fail("save() did not raise")
