import asyncio
import inspect
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import _AsyncGeneratorContextManager, asynccontextmanager
from typing import ClassVar
from uuid import uuid4

import pytest
from sqlalchemy import Column, ForeignKey, Integer, String
from sqlalchemy.orm import DeclarativeBase, relationship

from sqlalchemy_bind_manager import (
    SQLAlchemyBindManager,
    SQLAlchemyConfig,
)
from sqlalchemy_bind_manager._bind_manager import (
    SQLAlchemyAsyncBind,
    SQLAlchemyBind,
)
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, UnitOfWork

from .databases import databases, mysql_server, postgresql_server  # noqa: F401
from .unit_of_work.core.helpers import TIMEOUT


@pytest.fixture
def single_config():
    return SQLAlchemyConfig(
        engine_url=f"sqlite:///{uuid4()}.db",
        engine_options=dict(connect_args={"check_same_thread": False}),
    )


@pytest.fixture
def multiple_config():
    return {
        "default": SQLAlchemyConfig(
            engine_url=f"sqlite:///{uuid4()}.db",
            engine_options=dict(connect_args={"check_same_thread": False}),
        ),
        "async": SQLAlchemyConfig(
            engine_url=f"sqlite+aiosqlite:///{uuid4()}.db",
            engine_options=dict(connect_args={"check_same_thread": False}),
            async_engine=True,
        ),
    }


@pytest.fixture()
def sync_async_wrapper():
    """
    Tiny wrapper to allow calling sync and async methods using await.

    :return:
    """

    async def f(call):
        return await call if inspect.iscoroutine(call) else call

    return f


@pytest.fixture()
def sync_async_cm_wrapper():
    """
    Tiny wrapper to allow calling sync and async methods using await.

    :return:
    """

    @asynccontextmanager
    async def f(cm):
        if isinstance(cm, _AsyncGeneratorContextManager):
            async with cm as c:
                yield c
        else:
            with cm as c:
                yield c

    return f


@pytest.fixture
async def sa_manager() -> AsyncIterator[SQLAlchemyBindManager]:
    """Disposes the engines at the end of each test, as applications should."""
    config = {
        "sync": SQLAlchemyConfig(
            engine_url="sqlite://",
            engine_options=dict(connect_args={"check_same_thread": False}),
        ),
        "async": SQLAlchemyConfig(
            engine_url="sqlite+aiosqlite://",
            engine_options=dict(connect_args={"check_same_thread": False}),
            async_engine=True,
        ),
    }

    async with SQLAlchemyBindManager(config) as manager:
        yield manager


@pytest.fixture(params=["sync", "async"])
def sa_bind(request, sa_manager):
    return sa_manager.get_binds()[request.param]


@pytest.fixture
async def model_classes(sa_bind) -> tuple[type, type]:
    class Base(DeclarativeBase):
        pass

    class ParentModel(Base):
        __tablename__ = "parent_model"
        # required in order to access columns with server defaults
        # or SQL expression defaults, subsequent to a flush, without
        # triggering an expired load
        __mapper_args__: ClassVar = {"eager_defaults": True}

        model_id = Column(Integer, primary_key=True, autoincrement=True)
        name = Column(String)

        children = relationship(
            "ChildModel",
            back_populates="parent",
            cascade="all, delete-orphan",
            lazy="selectin",
        )

    class ChildModel(Base):
        __tablename__ = "child_model"
        # required in order to access columns with server defaults
        # or SQL expression defaults, subsequent to a flush, without
        # triggering an expired load
        __mapper_args__: ClassVar = {"eager_defaults": True}

        model_id = Column(Integer, primary_key=True, autoincrement=True)
        parent_model_id = Column(
            Integer, ForeignKey("parent_model.model_id"), nullable=False
        )
        name = Column(String)

        parent = relationship("ParentModel", back_populates="children", lazy="selectin")

    if isinstance(sa_bind, SQLAlchemyBind):
        Base.metadata.create_all(sa_bind.engine)
    else:
        async with sa_bind.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    return ParentModel, ChildModel


@pytest.fixture
async def model_class(model_classes: tuple[type, type]) -> type:
    return model_classes[0]


@pytest.fixture
def repository_class(
    sa_bind: SQLAlchemyBind | SQLAlchemyAsyncBind,
) -> type[SQLAlchemyAsyncRepository | SQLAlchemyRepository]:
    base_class = (
        SQLAlchemyRepository
        if isinstance(sa_bind, SQLAlchemyBind)
        else SQLAlchemyAsyncRepository
    )

    return base_class


@pytest.fixture
def uow_class(sa_bind):
    return AsyncUnitOfWork if isinstance(sa_bind, SQLAlchemyAsyncBind) else UnitOfWork


@pytest.fixture
def transaction(sa_bind, uow_class, sync_async_cm_wrapper):
    """Opens a transaction, for tests needing more than one."""
    uow = uow_class([sa_bind])

    def open_transaction(**options):
        return sync_async_cm_wrapper(uow.transaction(**options))

    return open_transaction


@pytest.fixture
async def active_uow(transaction):
    """A unit of work with a transaction active for the whole test."""
    async with transaction() as active_uow:
        yield active_uow


def _run_sync(coroutine):
    """Runs a coroutine that never suspends, in the current thread."""
    try:
        coroutine.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("The coroutine suspended")  # pragma: no cover


class HeldOperations:
    """
    Holds operations of a transaction, in child tasks or in worker threads.
    Errors of the operations are raised by `release()`.
    """

    def __init__(self, executor, cm_wrapper, *, in_thread: bool) -> None:
        self._executor = executor
        self._cm_wrapper = cm_wrapper
        self._in_thread = in_thread
        self._running: list[asyncio.Future] = []
        self._tasks: list[asyncio.Task] = []
        self._release_task = asyncio.Event()
        self._release_thread = threading.Event()

    async def __call__(self, active_uow, during=None) -> None:
        """
        Starts an operation of `active_uow` and returns once it has started. The
        operation lasts until `release()`, then it runs the `async def`
        function `during`, if any, and ends.
        """
        if self._in_thread:
            await self._start_in_thread(active_uow, during)
        else:
            await self._start_in_task(active_uow, during)

    async def _start_in_task(self, active_uow, during) -> None:
        entered = asyncio.Event()

        async def hold() -> None:
            async with self._cm_wrapper(active_uow.use_session()):
                entered.set()
                await self._release_task.wait()
                if during:
                    await during()

        task = asyncio.create_task(hold())
        self._running.append(task)
        self._tasks.append(task)
        waiter = asyncio.create_task(entered.wait())
        async with asyncio.timeout(TIMEOUT):
            await asyncio.wait([task, waiter], return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if not entered.is_set():
            await task  # Raises the error that stopped it

    async def _start_in_thread(self, active_uow, during) -> None:
        entered = threading.Event()

        def hold() -> None:
            with active_uow.use_session():
                entered.set()
                self._release_thread.wait(TIMEOUT)
                if during:
                    _run_sync(during())

        future = self._executor.submit(hold)
        self._running.append(asyncio.wrap_future(future))
        # A failure ends the future before `entered` is set
        async with asyncio.timeout(TIMEOUT):
            while not entered.is_set() and not future.done():
                await asyncio.sleep(0.001)
        if not entered.is_set():
            future.result(TIMEOUT)  # Raises the error that stopped it

    async def release(self) -> None:
        """Ends the operations, and raises the error of the first to fail."""
        self._release_task.set()
        self._release_thread.set()
        running, self._running = self._running, []
        async with asyncio.timeout(TIMEOUT):
            await asyncio.gather(*running)

    async def cancel(self) -> None:
        """Cancels the operations running in tasks, and waits for them."""
        for task in self._tasks:
            task.cancel()
        running, self._running = self._running, []
        async with asyncio.timeout(TIMEOUT):
            await asyncio.gather(*running, return_exceptions=True)


@pytest.fixture(params=["task", "thread"])
async def hold_operation(request, sync_async_cm_wrapper):
    """
    Holds an operation of a transaction in a child task or, for the sync
    class only, in a worker thread. The test ends it with `release()`, and
    otherwise the end of the test does, so an error in it fails the test.
    """
    in_thread = request.param == "thread"
    if in_thread:
        names = request.fixturenames
        bind = request.getfixturevalue(
            "file_bind" if "file_bind" in names else "sa_bind"
        )
        if isinstance(bind, SQLAlchemyAsyncBind):
            pytest.skip("Only the sync class runs in worker threads")

    with ThreadPoolExecutor() as executor:
        held = HeldOperations(executor, sync_async_cm_wrapper, in_thread=in_thread)
        yield held
        await held.release()
