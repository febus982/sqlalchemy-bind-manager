"""
Public methods of a repository built with a bind run in a transaction of their
own, on a copy of the repository bound to it: the calls they make on `self`
join it.
"""

import pytest

from sqlalchemy_bind_manager.exceptions import TransactionAlreadyActiveError
from sqlalchemy_bind_manager.repository import SQLAlchemyAsyncRepository


def custom_repository(base_class, model_class):
    """A repository with custom methods, of the same kind as `base_class`."""
    if issubclass(base_class, SQLAlchemyAsyncRepository):

        class AsyncCustom(base_class):
            _model = model_class

            async def rename(self, model_id, name):
                """Renames a model."""
                model = await self.get(model_id)
                model.name = name
                return await self.save(model)

            async def save_then_fail(self, model):
                await self.save(model)
                raise ValueError("after the save")

            async def find(self, *args, **kwargs):
                return await super().find(*args, **kwargs)

            def bound_to(self):
                # Not a coroutine: left as it is
                return self

        return AsyncCustom

    class Custom(base_class):
        _model = model_class

        def rename(self, model_id, name):
            """Renames a model."""
            model = self.get(model_id)
            model.name = name
            return self.save(model)

        def save_then_fail(self, model):
            self.save(model)
            raise ValueError("after the save")

        def find(self, *args, **kwargs):
            return super().find(*args, **kwargs)

        async def bound_to(self):
            # A coroutine: left as it is
            return self

    return Custom


@pytest.fixture
def custom_class(repository_class, model_class):
    return custom_repository(repository_class, model_class)


@pytest.fixture
async def stored(custom_class, sa_bind, model_class, sync_async_wrapper):
    repo = custom_class(bind=sa_bind)
    return await sync_async_wrapper(repo.save(model_class(name="a")))


async def test_calls_on_self_share_the_method_transaction(
    custom_class, sa_bind, stored, sync_async_wrapper, engine_events
):
    engine_events.clear()
    repo = custom_class(bind=sa_bind)

    await sync_async_wrapper(repo.rename(stored.model_id, "b"))

    assert engine_events == ["commit"]
    assert (await sync_async_wrapper(repo.get(stored.model_id))).name == "b"
    # The bound copy is discarded: the repository keeps its own transactions
    assert repo._bind is sa_bind


async def test_failing_method_rolls_back_its_calls(
    custom_class, sa_bind, model_class, stored, sync_async_wrapper
):
    repo = custom_class(bind=sa_bind)

    with pytest.raises(ValueError, match="after the save"):
        await sync_async_wrapper(repo.save_then_fail(model_class(name="b")))

    assert [m.name for m in await sync_async_wrapper(repo.find())] == ["a"]


async def test_override_calling_super_runs_once(
    custom_class, sa_bind, stored, sync_async_wrapper, engine_events
):
    engine_events.clear()
    repo = custom_class(bind=sa_bind)

    assert [m.name for m in await sync_async_wrapper(repo.find())] == ["a"]
    assert engine_events == ["commit"]


async def test_mixin_methods_are_wrapped(
    repository_class, model_class, sa_bind, stored, sync_async_wrapper, engine_events
):
    mixin = custom_repository(repository_class, model_class)

    class WithMixin(mixin):
        pass

    engine_events.clear()
    await sync_async_wrapper(WithMixin(bind=sa_bind).rename(stored.model_id, "b"))
    assert engine_events == ["commit"]


async def test_methods_of_the_other_kind_are_left_unchanged(custom_class, sa_bind):
    repo = custom_class(bind=sa_bind)
    result = repo.bound_to()
    if not isinstance(result, custom_class):
        result = await result
    assert result is repo


def test_wrapper_keeps_the_method_name_and_docstring(custom_class):
    assert custom_class.rename.__name__ == "rename"
    assert custom_class.rename.__doc__ == "Renames a model."


async def test_unit_of_work_runs_methods_in_its_transaction(
    custom_class, model_class, active_uow, sync_async_wrapper, engine_events
):
    repo = custom_class(uow=active_uow)
    model = await sync_async_wrapper(repo.save(model_class(name="a")))
    await sync_async_wrapper(repo.rename(model.model_id, "b"))
    assert engine_events == []


async def test_call_inside_a_session_block_is_still_refused(
    custom_class, sa_bind, stored, sync_async_cm_wrapper, sync_async_wrapper
):
    repo = custom_class(bind=sa_bind)
    async with sync_async_cm_wrapper(repo._session()):
        with pytest.raises(TransactionAlreadyActiveError):
            await sync_async_wrapper(repo.rename(stored.model_id, "b"))
