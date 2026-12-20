"""
Public methods of a repository built with a bind run in a transaction of their
own, on a copy of the repository bound to it: the calls they make on `self`
join it.
"""

import pytest

from sqlalchemy_bind_manager.exceptions import TransactionAlreadyActiveError
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)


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
    if issubclass(repository_class, SQLAlchemyAsyncRepository):

        class AsyncMixin:
            async def rename(self, model_id, name):
                model = await self.get(model_id)
                model.name = name
                return await self.save(model)

        mixin = AsyncMixin
    else:

        class Mixin:
            def rename(self, model_id, name):
                model = self.get(model_id)
                model.name = name
                return self.save(model)

        mixin = Mixin

    class WithMixin(mixin, repository_class):
        _model = model_class

    engine_events.clear()
    await sync_async_wrapper(WithMixin(bind=sa_bind).rename(stored.model_id, "b"))
    assert engine_events == ["commit"]


def test_sync_public_method_of_an_async_repository_is_refused(model_class):
    with pytest.raises(TypeError, match=r"Books\.cache_key is not async") as error:

        class Books(SQLAlchemyAsyncRepository):
            _model = model_class

            def cache_key(self, model_id):  # pragma: no cover
                return f"book:{model_id}"

    assert "every public method of an async repository must be" in str(error.value)


def test_sync_generator_of_an_async_repository_is_refused(model_class):
    with pytest.raises(TypeError, match=r"Books\.names is not async"):

        class Books(SQLAlchemyAsyncRepository):
            _model = model_class

            def names(self):  # pragma: no cover
                yield "a"


@pytest.mark.parametrize("kind", ["coroutine", "async generator"])
def test_async_public_method_of_a_sync_repository_is_refused(model_class, kind):
    with pytest.raises(TypeError, match=r"Books\.names is async") as error:
        if kind == "coroutine":

            class Books(SQLAlchemyRepository):
                _model = model_class

                async def names(self):  # pragma: no cover
                    return ["a"]

        else:

            class Books(SQLAlchemyRepository):
                _model = model_class

                async def names(self):  # pragma: no cover
                    yield "a"

    assert "Extend SQLAlchemyAsyncRepository" in str(error.value)


async def test_methods_of_the_other_kind_are_allowed_when_protected(
    repository_class, model_class, sa_bind
):
    if issubclass(repository_class, SQLAlchemyAsyncRepository):

        class AsyncBooks(repository_class):
            _model = model_class

            def _cache_key(self, model_id):
                return f"book:{model_id}"

        assert AsyncBooks(bind=sa_bind)._cache_key(1) == "book:1"
    else:

        class Books(repository_class):
            _model = model_class

            async def _cache_key(self, model_id):
                return f"book:{model_id}"

        assert await Books(bind=sa_bind)._cache_key(1) == "book:1"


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
    async with sync_async_cm_wrapper(repo._get_session()):
        with pytest.raises(TransactionAlreadyActiveError):
            await sync_async_wrapper(repo.rename(stored.model_id, "b"))
