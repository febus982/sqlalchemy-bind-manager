"""The patterns that docs/migration-v1.md recommends, checked at runtime."""

from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Self

import pytest
from sqlalchemy import String, event, insert, select, update
from sqlalchemy.exc import IntegrityError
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
from sqlalchemy_bind_manager.uow import (
    AsyncUnitOfWork,
    UnitOfWork,
    async_repository,
    repository,
)


class DuplicateError(Exception):
    """An error of the application, raised instead of the one of SQLAlchemy."""


@pytest.fixture
def translating_uow(uow_class, sa_bind, model_class):
    """A unit of work that overrides `transaction()`, as the guide shows."""

    class SyncApp(UnitOfWork):
        books = repository(model_class)

        @contextmanager
        def transaction(
            self, *, read_only: bool = False
        ) -> Generator[Self, None, None]:
            try:
                with super().transaction(read_only=read_only) as active_uow:
                    yield active_uow
            except IntegrityError as error:
                raise DuplicateError from error

    class AsyncApp(AsyncUnitOfWork):
        books = async_repository(model_class)

        @asynccontextmanager
        async def transaction(
            self, *, read_only: bool = False
        ) -> AsyncGenerator[Self, None]:
            try:
                async with super().transaction(read_only=read_only) as active_uow:
                    yield active_uow
            except IntegrityError as error:
                raise DuplicateError from error

    app = AsyncApp if uow_class is AsyncUnitOfWork else SyncApp
    return app([sa_bind])


@pytest.fixture
def stored_ids(translating_uow, sync_async_wrapper, sync_async_cm_wrapper):
    async def read() -> list[int]:
        transaction = translating_uow.transaction(read_only=True)
        async with sync_async_cm_wrapper(transaction) as active_uow:
            found = await sync_async_wrapper(active_uow.books.find())
            return [model.model_id for model in found]

    return read


async def test_overridden_transaction_yields_the_active_unit_of_work(
    translating_uow, model_class, stored_ids, sync_async_wrapper, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(translating_uow.transaction()) as active_uow:
        assert type(active_uow) is type(translating_uow)
        await sync_async_wrapper(active_uow.books.save(model_class(model_id=1)))

    assert await stored_ids() == [1]


async def test_overridden_transaction_translates_errors(
    translating_uow, model_class, stored_ids, sync_async_wrapper, sync_async_cm_wrapper
):
    with pytest.raises(DuplicateError):
        async with sync_async_cm_wrapper(translating_uow.transaction()) as active_uow:
            save = active_uow.books.save_many
            await sync_async_wrapper(save([model_class(model_id=1)]))
            await sync_async_wrapper(save([model_class(model_id=1)]))

    assert await stored_ids() == []


@pytest.fixture
def add_book(translating_uow, model_class, sync_async_wrapper, sync_async_cm_wrapper):
    """Joins the transaction of its caller, or opens one."""

    async def write(active_uow, model_id: int) -> None:
        model = model_class(model_id=model_id)
        await sync_async_wrapper(active_uow.books.save(model))

    async def add(model_id: int, active_uow=None) -> None:
        if active_uow is not None:
            return await write(active_uow, model_id)
        async with sync_async_cm_wrapper(translating_uow.transaction()) as own_uow:
            await write(own_uow, model_id)

    return add


async def test_helper_joins_the_callers_transaction(
    translating_uow, add_book, stored_ids, sync_async_cm_wrapper
):
    with pytest.raises(RuntimeError, match="stop"):
        async with sync_async_cm_wrapper(translating_uow.transaction()) as active_uow:
            await add_book(1, active_uow)
            raise RuntimeError("stop")

    assert await stored_ids() == []


async def test_helper_opens_its_own_transaction(add_book, stored_ids):
    await add_book(1)

    assert await stored_ids() == [1]


async def test_repository_chosen_by_name(
    translating_uow, model_class, stored_ids, sync_async_wrapper, sync_async_cm_wrapper
):
    name = "books"
    async with sync_async_cm_wrapper(translating_uow.transaction()) as active_uow:
        books = getattr(active_uow, name)
        await sync_async_wrapper(books.save(model_class(model_id=1)))

    assert await stored_ids() == [1]


@pytest.fixture
def add_once_repository(uow_class, sa_bind, model_class):
    """Ignores a model that is already stored, with a savepoint."""

    class SyncBooks(SQLAlchemyRepository):
        _model = model_class

        def add_once(self, model) -> bool:
            try:
                with self._use_session() as session, session.begin_nested():
                    self.save(model)
            except IntegrityError:
                return False
            return True

    class AsyncBooks(SQLAlchemyAsyncRepository):
        _model = model_class

        async def add_once(self, model) -> bool:
            try:
                async with self._use_session() as session, session.begin_nested():
                    await self.save(model)
            except IntegrityError:
                return False
            return True

    books = AsyncBooks if uow_class is AsyncUnitOfWork else SyncBooks
    return books(bind=sa_bind)


async def test_method_that_recovers_from_an_error_with_a_bind(
    add_once_repository, model_class, stored_ids, sync_async_wrapper
):
    add_once = add_once_repository.add_once

    assert await sync_async_wrapper(add_once(model_class(model_id=1))) is True
    assert await sync_async_wrapper(add_once(model_class(model_id=1))) is False
    assert await stored_ids() == [1]


async def test_bulk_update_changes_the_loaded_models(
    translating_uow, model_class, sync_async_wrapper, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(translating_uow.transaction()) as active_uow:
        model = model_class(model_id=1, name="old")
        await sync_async_wrapper(active_uow.books.save(model))
        async with sync_async_cm_wrapper(active_uow.use_session()) as session:
            await sync_async_wrapper(
                session.execute(update(model_class).values(name="new"))
            )

        assert model.name == "new"


@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("is_async", [True, False])
async def test_savepoint_before_the_first_write_on_sqlite(
    tmp_path,
    model_class,
    is_async,
    configured,
    sync_async_wrapper,
    sync_async_cm_wrapper,
):
    driver = "sqlite+aiosqlite" if is_async else "sqlite"
    sa_manager = SQLAlchemyBindManager(
        SQLAlchemyConfig(
            engine_url=f"{driver}:///{tmp_path / 'test.db'}", async_engine=is_async
        )
    )
    if is_async:
        bind = sa_manager.get_async_bind()
        engine = bind.engine.sync_engine
    else:
        bind = sa_manager.get_sync_bind()
        engine = bind.engine

    if configured:

        @event.listens_for(engine, "connect")
        def disable_driver_transactions(dbapi_connection, connection_record):
            dbapi_connection.isolation_level = None

        @event.listens_for(engine, "begin")
        def begin(connection):
            connection.exec_driver_sql("BEGIN")

    if is_async:
        async with bind.engine.begin() as connection:
            await connection.run_sync(model_class.metadata.create_all)
        uow = AsyncUnitOfWork([bind])
        repo = SQLAlchemyAsyncRepository(bind=bind, model_class=model_class)
    else:
        model_class.metadata.create_all(engine)
        uow = UnitOfWork([bind])
        repo = SQLAlchemyRepository(bind=bind, model_class=model_class)

    async with sa_manager:
        with pytest.raises(RuntimeError):
            async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
                async with sync_async_cm_wrapper(active_uow.savepoint()):
                    async with sync_async_cm_wrapper(
                        active_uow.use_session()
                    ) as session:
                        session.add(model_class(model_id=1, name="inside"))
                        await sync_async_wrapper(session.flush())
                raise RuntimeError

        # Without the configuration, the savepoint committed by itself
        stored = await sync_async_wrapper(repo.find())
        assert len(stored) == (0 if configured else 1)


class ServerBase(DeclarativeBase):
    pass


class ServerModel(ServerBase):
    __tablename__ = "server_model"

    model_id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(20))


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def any_bind(request, databases):
    """A bind for each database engine, sync and async."""
    config = SQLAlchemyConfig(
        engine_url=databases.url("main", is_async=request.param),
        async_engine=request.param,
    )
    async with SQLAlchemyBindManager(config) as manager:
        if request.param:
            bind = manager.get_async_bind()
            async with bind.engine.begin() as connection:
                await connection.run_sync(ServerModel.metadata.create_all)
        else:
            bind = manager.get_sync_bind()
            ServerModel.metadata.create_all(bind.engine)
        yield bind


def _unit_of_work(bind):
    return (AsyncUnitOfWork if isinstance(bind, SQLAlchemyAsyncBind) else UnitOfWork)(
        [bind]
    )


@pytest.mark.parametrize("use_savepoint", [False, True])
async def test_error_caught_from_execute_raises_nothing(
    any_bind,
    databases,
    use_savepoint,
    sync_async_wrapper,
    sync_async_cm_wrapper,
):
    uow = _unit_of_work(any_bind)

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.use_session()) as session:
            statement = insert(ServerModel).values(model_id=1, name="first")
            await sync_async_wrapper(session.execute(statement))
            with pytest.raises(IntegrityError):
                if use_savepoint:
                    async with sync_async_cm_wrapper(active_uow.savepoint()):
                        await sync_async_wrapper(session.execute(statement))
                else:
                    await sync_async_wrapper(session.execute(statement))

    async with (
        sync_async_cm_wrapper(uow.transaction(read_only=True)) as active_uow,
        sync_async_cm_wrapper(active_uow.use_session()) as session,
    ):
        rows = await sync_async_wrapper(session.execute(select(ServerModel.name)))
    # PostgreSQL discards the whole transaction without an error
    lost = databases.engine == "postgresql" and not use_savepoint
    assert rows.scalars().all() == ([] if lost else ["first"])


async def test_locking_a_row_again_refreshes_it_only_with_populate_existing(
    any_bind, databases, sync_async_wrapper, sync_async_cm_wrapper
):
    if databases.engine == "sqlite":
        pytest.skip("SQLite has no row locks")
    uow, other = _unit_of_work(any_bind), _unit_of_work(any_bind)
    lock = select(ServerModel).where(ServerModel.model_id == 1).with_for_update()

    async def execute(unit_of_work, statement):
        async with sync_async_cm_wrapper(unit_of_work.transaction()) as active:
            async with sync_async_cm_wrapper(active.use_session()) as session:
                await sync_async_wrapper(session.execute(statement))

    await execute(uow, insert(ServerModel).values(model_id=1, name="old"))
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        async with sync_async_cm_wrapper(active_uow.use_session()) as session:
            model = await sync_async_wrapper(session.get(ServerModel, 1))
            await execute(other, update(ServerModel).values(name="new"))

            result = await sync_async_wrapper(session.execute(lock))
            assert result.scalar_one() is model
            assert model.name == "old"
            refresh = lock.execution_options(populate_existing=True)
            result = await sync_async_wrapper(session.execute(refresh))
            assert result.scalar_one() is model
            assert model.name == "new"


async def test_data_of_a_transaction_is_created_in_transaction(
    uow_class, sa_bind, sync_async_cm_wrapper
):
    class SyncApp(UnitOfWork):
        events: list[str]

        @contextmanager
        def transaction(
            self, *, read_only: bool = False
        ) -> Generator[Self, None, None]:
            with super().transaction(read_only=read_only) as active_uow:
                active_uow.events = []
                yield active_uow

    class AsyncApp(AsyncUnitOfWork):
        events: list[str]

        @asynccontextmanager
        async def transaction(
            self, *, read_only: bool = False
        ) -> AsyncGenerator[Self, None]:
            async with super().transaction(read_only=read_only) as active_uow:
                active_uow.events = []
                yield active_uow

    uow = (AsyncApp if uow_class is AsyncUnitOfWork else SyncApp)([sa_bind])
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        active_uow.events.append("first")
    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        assert active_uow.events == []
    assert not hasattr(uow, "events")


async def test_repository_with_a_bind_does_not_keep_attributes(
    repository_class, sa_bind, model_class, sync_async_wrapper
):
    class SyncRepository(SQLAlchemyRepository):
        def remember(self):
            self.cache = "value"
            return self.cache

    class AsyncRepository(SQLAlchemyAsyncRepository):
        async def remember(self):
            self.cache = "value"
            return self.cache

    is_async = repository_class is SQLAlchemyAsyncRepository
    repo = (AsyncRepository if is_async else SyncRepository)(
        bind=sa_bind, model_class=model_class
    )
    assert await sync_async_wrapper(repo.remember()) == "value"
    assert not hasattr(repo, "cache")
