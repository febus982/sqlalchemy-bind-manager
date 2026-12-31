from sqlalchemy import func, select, text

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.async_ import AsyncUnitOfWork
from sqlalchemy_bind_manager._unit_of_work.guard import NO_TRANSACTION_MESSAGE
from sqlalchemy_bind_manager._unit_of_work.sync import UnitOfWork
from sqlalchemy_bind_manager.exceptions import NoActiveTransactionError

TIMEOUT = 5


def new_uow(bind):
    return (AsyncUnitOfWork if isinstance(bind, SQLAlchemyAsyncBind) else UnitOfWork)(
        [bind]
    )


async def count_rows(bind, model_class, cm_wrapper, wrapper) -> int:
    async with cm_wrapper(new_uow(bind).transaction()) as active_uow:
        return await wrapper(
            session_of(active_uow).scalar(select(func.count()).select_from(model_class))
        )


async def create_item_table(uow, cm_wrapper, wrapper) -> None:
    async with cm_wrapper(uow.transaction()) as active_uow:
        await wrapper(
            session_of(active_uow).execute(
                text("CREATE TABLE item (id INTEGER PRIMARY KEY)")
            )
        )


async def count_items(uow, cm_wrapper, wrapper) -> int:
    async with cm_wrapper(uow.transaction()) as active_uow:
        result = await wrapper(
            session_of(active_uow).execute(text("SELECT id FROM item"))
        )
        return len(result.all())


# Much slower than the timeouts of the tests, but bounded: no thread runs for long
slow_query = text(
    "WITH RECURSIVE c(x) AS "
    "(SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 3000000) "
    "SELECT count(*) FROM c"
)


def session_of(active_uow):
    """
    The session of an active unit of work, outside the concurrency guard, so
    tests can set up and inspect state while operations are held.
    """
    if active_uow._active_session is None:
        raise NoActiveTransactionError(NO_TRANSACTION_MESSAGE)
    return active_uow._active_session
