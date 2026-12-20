import pytest

from sqlalchemy_bind_manager.exceptions import ReadOnlyTransactionError


@pytest.fixture
def bind_repo(repository_class, model_class, sa_bind):
    return repository_class(model_class=model_class, bind=sa_bind)


async def stored_names(repository_class, model_class, transaction, sync_async_wrapper):
    async with transaction() as active_uow:
        models = await sync_async_wrapper(
            repository_class(uow=active_uow, model_class=model_class).find()
        )
        return sorted(model.name for model in models)


async def test_unit_of_work_repository_yields_itself(
    repository_class, model_class, active_uow, sync_async_cm_wrapper
):
    repo = repository_class(uow=active_uow, model_class=model_class)
    async with sync_async_cm_wrapper(repo._transaction()) as bound:
        assert bound is repo


async def test_unit_of_work_decides_read_only(
    repository_class, model_class, active_uow, sync_async_cm_wrapper, sync_async_wrapper
):
    repo = repository_class(uow=active_uow, model_class=model_class)
    async with sync_async_cm_wrapper(repo._transaction(read_only=True)) as bound:
        await sync_async_wrapper(bound.save(model_class(name="a")))


async def test_bind_operations_share_one_transaction(
    bind_repo,
    repository_class,
    model_class,
    transaction,
    sync_async_cm_wrapper,
    sync_async_wrapper,
    engine_events,
):
    async with sync_async_cm_wrapper(bind_repo._transaction()) as bound:
        assert bound is not bind_repo
        model = await sync_async_wrapper(bound.save(model_class(name="a")))
        loaded = await sync_async_wrapper(bound.get(model.model_id))
        assert loaded is model  # same session
        await sync_async_wrapper(bound.save(model_class(name="b")))
        assert engine_events == []
    assert engine_events == ["commit"]

    assert await stored_names(
        repository_class, model_class, transaction, sync_async_wrapper
    ) == ["a", "b"]


async def test_bind_failure_rolls_back_every_operation(
    bind_repo,
    repository_class,
    model_class,
    transaction,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    with pytest.raises(RuntimeError):
        async with sync_async_cm_wrapper(bind_repo._transaction()) as bound:
            await sync_async_wrapper(bound.save(model_class(name="a")))
            raise RuntimeError

    assert (
        await stored_names(
            repository_class, model_class, transaction, sync_async_wrapper
        )
        == []
    )


async def test_bind_read_only_refuses_writes(
    bind_repo, model_class, sync_async_cm_wrapper, sync_async_wrapper
):
    with pytest.raises(ReadOnlyTransactionError):
        async with sync_async_cm_wrapper(
            bind_repo._transaction(read_only=True)
        ) as bound:
            await sync_async_wrapper(bound.save(model_class(name="a")))


async def test_nested_blocks_share_the_transaction(bind_repo, sync_async_cm_wrapper):
    async with sync_async_cm_wrapper(bind_repo._transaction()) as bound:
        async with sync_async_cm_wrapper(bound._transaction()) as nested:
            assert nested is bound


async def test_bind_repository_stays_independent(
    bind_repo, model_class, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(bind_repo._transaction()):
        pass
    await sync_async_wrapper(bind_repo.save(model_class(name="a")))
    assert bind_repo._own_uow is not None
