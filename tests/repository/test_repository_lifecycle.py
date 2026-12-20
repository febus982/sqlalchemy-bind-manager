from unittest.mock import MagicMock

import pytest

from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    InvalidModelError,
    NoActiveTransactionError,
)
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, UnitOfWork
from tests.unit_of_work.core.helpers import session_of


def test_session_keyword_is_refused(repository_class, model_class):
    with pytest.raises(InvalidConfigError, match=r"transaction\(\)"):
        repository_class(session=MagicMock(), model_class=model_class)


def test_session_keyword_is_refused_with_a_custom_constructor(
    repository_class, model_class
):
    class CustomRepository(repository_class):
        _model = model_class

        def __init__(self, *, uow, clock):
            super().__init__(uow=uow)  # pragma: no cover

    with pytest.raises(InvalidConfigError, match=r"transaction\(\)"):
        CustomRepository(session=MagicMock(), clock=None)


async def test_uow_and_bind_together_are_refused(
    repository_class, model_class, sa_bind, active_uow
):
    with pytest.raises(InvalidConfigError, match=r"transaction\(\)"):
        repository_class(uow=active_uow, model_class=model_class, bind=sa_bind)


def test_bind_that_is_not_a_bind_is_refused(repository_class, model_class):
    with pytest.raises(InvalidConfigError, match="bind manager"):
        repository_class(model_class=model_class, bind=MagicMock())


async def test_arguments_by_position_are_refused(
    repository_class, model_class, sa_bind, active_uow
):
    for first in (active_uow, sa_bind):
        with pytest.raises(TypeError, match="positional"):
            repository_class(first, model_class)


async def test_other_objects_are_refused(
    repository_class, model_class, sa_bind, active_uow
):
    other_class = (
        UnitOfWork if isinstance(active_uow, AsyncUnitOfWork) else AsyncUnitOfWork
    )
    for value in (sa_bind, session_of(active_uow), None, MagicMock(spec=other_class)):
        with pytest.raises(InvalidConfigError, match=r"transaction\(\)"):
            repository_class(uow=value, model_class=model_class)


async def test_inactive_unit_of_work_is_refused_at_the_first_call(
    repository_class, model_class, sa_bind, uow_class, sync_async_wrapper
):
    repo = repository_class(uow=uow_class([sa_bind]), model_class=model_class)
    with pytest.raises(NoActiveTransactionError):
        await sync_async_wrapper(repo.find())


async def test_repository_is_unusable_after_the_block(
    repository_class,
    model_class,
    sa_bind,
    uow_class,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
    with pytest.raises(NoActiveTransactionError):
        await sync_async_wrapper(repo.find())


def test_repository_fails_if_no_model_or_wrong_model(repository_class, active_uow):
    class ExtendedClassRepo(repository_class): ...

    class SomeObject: ...

    with pytest.raises(InvalidModelError):
        ExtendedClassRepo(uow=active_uow)

    with pytest.raises(InvalidModelError):
        repository_class(uow=active_uow)

    with pytest.raises(InvalidModelError):
        repository_class(uow=active_uow, model_class=SomeObject)


def test_repository_initialise_with_valid_model(
    model_class, repository_class, active_uow
):
    class ExtendedModel(repository_class):
        _model = model_class

    ExtendedModel(uow=active_uow)
    repository_class(uow=active_uow, model_class=model_class)
