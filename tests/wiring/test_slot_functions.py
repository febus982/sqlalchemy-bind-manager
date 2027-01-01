import pytest

from sqlalchemy_bind_manager.exceptions import InvalidModelError
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager.uow import (
    AsyncUnitOfWork,
    UnitOfWork,
    async_repository,
    repository,
)


@pytest.fixture
def slot_function(uow_class):
    return async_repository if uow_class is AsyncUnitOfWork else repository


async def test_model_builds_the_generic_repository(
    uow_class,
    sa_bind,
    slot_function,
    model_class,
    repository_class,
    sync_async_cm_wrapper,
):
    class App(uow_class):
        books = slot_function(model_class)

    async with sync_async_cm_wrapper(App([sa_bind]).transaction()) as active_uow:
        assert type(active_uow.books) is repository_class
        assert active_uow.books._model is model_class


async def test_repository_class_uses_its_model(
    uow_class,
    sa_bind,
    slot_function,
    model_class,
    repository_class,
    sync_async_cm_wrapper,
):
    class Custom(repository_class):
        _model = model_class

    class App(uow_class):
        books = slot_function(Custom)

    async with sync_async_cm_wrapper(App([sa_bind]).transaction()) as active_uow:
        assert type(active_uow.books) is Custom
        assert active_uow.books._model is model_class


def test_repository_class_without_model_raises(slot_function, repository_class):
    with pytest.raises(InvalidModelError, match=r"_model") as error:
        slot_function(repository_class)
    assert repository_class.__name__ in str(error.value)


def test_repository_class_with_unmapped_model_raises(slot_function, repository_class):
    class Custom(repository_class):
        _model = object

    with pytest.raises(InvalidModelError, match=r"Custom"):
        slot_function(Custom)


def test_unmapped_model_raises(slot_function):
    with pytest.raises(InvalidModelError, match=r"NotAModel"):
        slot_function(type("NotAModel", (), {}))


@pytest.mark.parametrize("make_target", [lambda model: model(), lambda model: "books"])
def test_non_class_target_raises(slot_function, model_class, make_target):
    with pytest.raises(InvalidModelError):
        slot_function(make_target(model_class))


def test_wrong_kind_function_raises_type_error(model_class):
    with pytest.raises(TypeError, match=r"use repository\(\)"):

        class App(UnitOfWork):
            books = async_repository(model_class)

    with pytest.raises(TypeError, match=r"use async_repository\(\)"):

        class AsyncApp(AsyncUnitOfWork):
            books = repository(model_class)


def test_repository_class_of_the_wrong_kind_raises(model_class):
    class Sync(SQLAlchemyRepository):
        _model = model_class

    class Async(SQLAlchemyAsyncRepository):
        _model = model_class

    with pytest.raises(TypeError, match=r"use repository\(\)"):
        async_repository(Sync)

    with pytest.raises(TypeError, match=r"use async_repository\(\)"):
        repository(Async)
