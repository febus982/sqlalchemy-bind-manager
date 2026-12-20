from unittest.mock import MagicMock

import pytest

from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    InvalidModelError,
    NoActiveTransactionError,
)
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, UnitOfWork


def test_session_keyword_is_refused(repository_class, model_class):
    with pytest.raises(InvalidConfigError, match=r"transaction\(\)"):
        repository_class(session=MagicMock(), model_class=model_class)


def test_session_keyword_is_refused_with_a_custom_constructor(
    repository_class, model_class
):
    class CustomRepository(repository_class):
        _model = model_class

        def __init__(self, *, tx, clock):
            super().__init__(tx=tx)  # pragma: no cover

    with pytest.raises(InvalidConfigError, match=r"transaction\(\)"):
        CustomRepository(session=MagicMock(), clock=None)


async def test_tx_and_bind_together_are_refused(
    repository_class, model_class, sa_bind, tx
):
    with pytest.raises(InvalidConfigError, match=r"transaction\(\)"):
        repository_class(tx=tx, model_class=model_class, bind=sa_bind)


def test_bind_that_is_not_a_bind_is_refused(repository_class, model_class):
    with pytest.raises(InvalidConfigError, match="bind manager"):
        repository_class(model_class=model_class, bind=MagicMock())


async def test_arguments_by_position_are_refused(
    repository_class, model_class, sa_bind, tx
):
    for first in (tx, sa_bind):
        with pytest.raises(TypeError, match="positional"):
            repository_class(first, model_class)


async def test_other_objects_are_refused(repository_class, model_class, sa_bind, tx):
    other_class = UnitOfWork if isinstance(tx, AsyncUnitOfWork) else AsyncUnitOfWork
    for value in (sa_bind, tx.session, None, MagicMock(spec=other_class)):
        with pytest.raises(InvalidConfigError, match=r"transaction\(\)"):
            repository_class(tx=value, model_class=model_class)


def test_inactive_unit_of_work_is_refused(
    repository_class, model_class, sa_bind, uow_class
):
    with pytest.raises(NoActiveTransactionError):
        repository_class(tx=uow_class([sa_bind]), model_class=model_class)


async def test_repository_is_unusable_after_the_block(
    repository_class,
    model_class,
    sa_bind,
    uow_class,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as tx:
        repo = repository_class(tx=tx, model_class=model_class)
    with pytest.raises(NoActiveTransactionError):
        await sync_async_wrapper(repo.find())


def test_repository_fails_if_no_model_or_wrong_model(repository_class, tx):
    class ExtendedClassRepo(repository_class): ...

    class SomeObject: ...

    with pytest.raises(InvalidModelError):
        ExtendedClassRepo(tx=tx)

    with pytest.raises(InvalidModelError):
        repository_class(tx=tx)

    with pytest.raises(InvalidModelError):
        repository_class(tx=tx, model_class=SomeObject)


def test_repository_initialise_with_valid_model(model_class, repository_class, tx):
    class ExtendedModel(repository_class):
        _model = model_class

    ExtendedModel(tx=tx)
    repository_class(tx=tx, model_class=model_class)
