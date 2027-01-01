"""
Errors of the database caught inside a transaction. PostgreSQL then refuses every
statement, and turns the commit into a rollback without reporting an error.
"""

import asyncio

import pytest
from sqlalchemy import create_engine, event, insert, select, text
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    OperationalError,
    PendingRollbackError,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import (
    SQLAlchemyAsyncBind,
    SQLAlchemyBindManager,
    SQLAlchemyConfig,
)
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, UnitOfWork

from .helpers import session_of


class Base(DeclarativeBase):
    pass


class Row(Base):
    __tablename__ = "caught_errors"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def bind(request, databases):
    config = SQLAlchemyConfig(
        engine_url=databases.url("main", is_async=request.param),
        async_engine=request.param,
        # One connection: each transaction gets the one of the transaction before
        engine_options={"pool_size": 1, "max_overflow": 0},
    )
    async with SQLAlchemyBindManager(config) as manager:
        if request.param:
            bind = manager.get_async_bind()
            async with bind.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        else:
            bind = manager.get_sync_bind()
            Base.metadata.create_all(bind.engine)
        yield bind


@pytest.fixture
def uow(bind):
    is_async = isinstance(bind, SQLAlchemyAsyncBind)
    return (AsyncUnitOfWork if is_async else UnitOfWork)([bind])


@pytest.fixture
def statements(bind):
    """The statements sent to the database."""
    is_async = isinstance(bind, SQLAlchemyAsyncBind)
    sent: list[str] = []
    event.listen(
        bind.engine.sync_engine if is_async else bind.engine,
        "before_cursor_execute",
        lambda connection, cursor, statement, *args: sent.append(statement),
    )
    return sent


@pytest.fixture
def stored(uow, sync_async_cm_wrapper, sync_async_wrapper):
    async def _stored() -> list[int]:
        async with sync_async_cm_wrapper(uow.transaction(read_only=True)) as active_uow:
            result = await sync_async_wrapper(
                session_of(active_uow).execute(select(Row.id).order_by(Row.id))
            )
            return list(result.scalars())

    return _stored


def loses_the_transaction(databases) -> bool:
    return databases.engine == "postgresql"


@pytest.mark.parametrize("through", ["session", "connection"])
async def test_lost_transaction_raises(
    databases, uow, stored, through, sync_async_cm_wrapper, sync_async_wrapper
):
    hooks = []

    async def block():
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            active_uow.after_commit(lambda: hooks.append("ran"))
            target = session_of(active_uow)
            if through == "connection":
                target = await sync_async_wrapper(target.connection())
            await sync_async_wrapper(target.execute(insert(Row).values(id=1)))
            with pytest.raises(IntegrityError):
                await sync_async_wrapper(target.execute(insert(Row).values(id=1)))

    if loses_the_transaction(databases):
        with pytest.raises(PendingRollbackError, match="savepoint"):
            await block()
        assert (await stored(), hooks) == ([], [])
    else:
        await block()
        assert (await stored(), hooks) == ([1], ["ran"])

    # The unit of work and its connection stay usable
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session_of(active_uow).add(Row(id=2))
    assert 2 in await stored()


async def test_error_caught_outside_a_savepoint_commits(
    uow, stored, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session = session_of(active_uow)
        await sync_async_wrapper(session.execute(insert(Row).values(id=1)))
        with pytest.raises(IntegrityError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                await sync_async_wrapper(session.execute(insert(Row).values(id=1)))

    assert await stored() == [1]


async def test_error_caught_inside_a_savepoint_raises(
    databases, uow, stored, sync_async_cm_wrapper, sync_async_wrapper
):
    if not loses_the_transaction(databases):
        pytest.skip("The savepoint still works after the error")

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session = session_of(active_uow)
        await sync_async_wrapper(session.execute(insert(Row).values(id=1)))
        with pytest.raises(PendingRollbackError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                with pytest.raises(IntegrityError):
                    await sync_async_wrapper(session.execute(insert(Row).values(id=1)))

    assert await stored() == [1]


async def test_repository_method_that_catches_an_error_raises(
    databases, bind, stored, sync_async_wrapper
):
    class SyncRows(SQLAlchemyRepository[Row]):
        _model = Row

        def add_twice(self):
            with self._use_session() as session:
                session.execute(insert(Row).values(id=1))
                with pytest.raises(IntegrityError):
                    session.execute(insert(Row).values(id=1))

    class AsyncRows(SQLAlchemyAsyncRepository[Row]):
        _model = Row

        async def add_twice(self):
            async with self._use_session() as session:
                await session.execute(insert(Row).values(id=1))
                with pytest.raises(IntegrityError):
                    await session.execute(insert(Row).values(id=1))

    is_async = isinstance(bind, SQLAlchemyAsyncBind)
    repo = (AsyncRows if is_async else SyncRows)(bind=bind)
    if loses_the_transaction(databases):
        with pytest.raises(PendingRollbackError):
            await sync_async_wrapper(repo.add_twice())
        assert await stored() == []
    else:
        await sync_async_wrapper(repo.add_twice())
        assert await stored() == [1]


async def test_rollback_of_the_session_after_the_error_commits_the_rest(
    uow, stored, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session = session_of(active_uow)
        with pytest.raises(DBAPIError):
            await sync_async_wrapper(session.execute(text("not a statement")))
        await sync_async_wrapper(session.rollback())
        begun = session.begin()
        if isinstance(session, AsyncSession):
            await begun
        session.add(Row(id=1))

    assert await stored() == [1]


async def test_transaction_without_errors_sends_no_other_statement(
    uow, statements, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await sync_async_wrapper(
            session_of(active_uow).execute(insert(Row).values(id=1))
        )
    assert len(statements) == 1

    # Nor the one that uses the connection after an error
    with pytest.raises(IntegrityError):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            await sync_async_wrapper(
                session_of(active_uow).execute(insert(Row).values(id=1))
            )
    statements.clear()
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        await sync_async_wrapper(
            session_of(active_uow).execute(insert(Row).values(id=2))
        )
    assert len(statements) == 1


def checks(statements) -> list[str]:
    """The queries sent to test a transaction."""
    return [statement for statement in statements if "SELECT 1" in statement]


async def test_savepoint_without_errors_sends_no_check(
    uow, statements, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.savepoint()):
            await sync_async_wrapper(
                session_of(active_uow).execute(insert(Row).values(id=1))
            )
    async with sync_async_cm_wrapper(uow.transaction(read_only=True)) as active_uow:
        await sync_async_wrapper(session_of(active_uow).execute(select(Row.id)))

    assert any("INSERT" in statement for statement in statements)
    assert checks(statements) == []


async def test_caught_error_sends_one_check(
    uow, statements, sync_async_cm_wrapper, sync_async_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session = session_of(active_uow)
        await sync_async_wrapper(session.execute(insert(Row).values(id=1)))
        with pytest.raises(IntegrityError):
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                await sync_async_wrapper(session.execute(insert(Row).values(id=1)))

    assert len(checks(statements)) == 1


@pytest.fixture
def deadlock(databases, sync_async_wrapper):
    """
    Makes the transaction of a session the victim of a deadlock. MySQL rolls back
    the transaction that changed fewer rows: the other one inserts many.
    """
    if databases.engine != "mysql":
        pytest.skip("Only MySQL accepts statements after rolling back a deadlock")
    engine = create_engine(databases.url("main", is_async=False))

    def lock(row_id):
        return select(Row.id).where(Row.id == row_id).with_for_update()

    async def _deadlock(session) -> None:
        with engine.connect() as other:
            other.execute(insert(Row), [{"id": i} for i in range(1000, 1100)])
            other.execute(lock(2))
            await sync_async_wrapper(session.execute(lock(1)))
            waiting = asyncio.create_task(asyncio.to_thread(other.execute, lock(1)))
            await asyncio.sleep(0.1)
            try:
                await sync_async_wrapper(session.execute(lock(2)))
            finally:
                await waiting

    with engine.begin() as connection:
        connection.execute(insert(Row), [{"id": 1}, {"id": 2}])
    yield _deadlock
    engine.dispose()


@pytest.mark.parametrize("savepoint", ["none", "after", "around"])
async def test_deadlock_on_mysql_raises(
    uow, stored, deadlock, savepoint, sync_async_cm_wrapper, sync_async_wrapper
):
    hooks = []
    with pytest.raises(PendingRollbackError, match="deadlock"):
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            active_uow.after_commit(lambda: hooks.append("ran"))
            session = session_of(active_uow)
            await sync_async_wrapper(session.execute(insert(Row).values(id=3)))
            with pytest.raises(OperationalError):
                if savepoint == "around":
                    async with sync_async_cm_wrapper(active_uow.savepoint()):
                        await deadlock(session)
                else:
                    await deadlock(session)
            if savepoint == "after":
                with pytest.raises(PendingRollbackError, match="deadlock"):
                    async with sync_async_cm_wrapper(active_uow.savepoint()):
                        pass

    assert (await stored(), hooks) == ([1, 2], [])

    # The same connection, in a new transaction
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session_of(active_uow).add(Row(id=4))
    assert await stored() == [1, 2, 4]
