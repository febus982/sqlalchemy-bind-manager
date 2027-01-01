import pytest

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.async_ import AsyncUnitOfWork
from sqlalchemy_bind_manager._unit_of_work.sync import UnitOfWork
from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    NoActiveTransactionError,
    UnsupportedBindError,
)


@pytest.mark.parametrize(
    "make_binds",
    [
        pytest.param(lambda bind: [], id="empty"),
        pytest.param(lambda bind: [bind, bind], id="two-binds"),
        pytest.param(lambda bind: bind, id="not-a-sequence"),
        pytest.param(lambda bind: None, id="none"),
        pytest.param(lambda bind: ["x"], id="not-a-bind"),
    ],
)
def test_invalid_binds(sa_bind, uow_class, make_binds):
    with pytest.raises(InvalidConfigError):
        uow_class(make_binds(sa_bind))


def test_bind_of_the_wrong_kind(sa_bind):
    wrong_class = (
        UnitOfWork if isinstance(sa_bind, SQLAlchemyAsyncBind) else AsyncUnitOfWork
    )
    with pytest.raises(UnsupportedBindError):
        wrong_class([sa_bind])


async def test_session_without_transaction(sa_bind, uow_class, sync_async_cm_wrapper):
    uow = uow_class([sa_bind])
    with pytest.raises(NoActiveTransactionError, match=r"transaction\(\)"):
        async with sync_async_cm_wrapper(uow.use_session()):
            pass  # pragma: no cover


async def test_several_binds_mention_two_phase_commit(sa_bind, uow_class):
    with pytest.raises(InvalidConfigError, match="two-phase commit"):
        uow_class([sa_bind, sa_bind])
