#  Copyright (c) 2024 Federico Busetti <729029+febus982@users.noreply.github.com>
#
#  Permission is hereby granted, free of charge, to any person obtaining a
#  copy of this software and associated documentation files (the "Software"),
#  to deal in the Software without restriction, including without limitation
#  the rights to use, copy, modify, merge, publish, distribute, sublicense,
#  and/or sell copies of the Software, and to permit persons to whom the
#  Software is furnished to do so, subject to the following conditions:
#
#  The above copyright notice and this permission notice shall be included in
#  all copies or substantial portions of the Software.
#
#  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
#  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
#  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
#  THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
#  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
#  FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
#  DEALINGS IN THE SOFTWARE.

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event
from sqlalchemy.util import await_only

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.async_ import AsyncUnitOfWork
from sqlalchemy_bind_manager._unit_of_work.sync import UnitOfWork

from .helpers import TIMEOUT
from .helpers import count_rows as _count_rows


@pytest.fixture
def uow_class(sa_bind):
    return AsyncUnitOfWork if isinstance(sa_bind, SQLAlchemyAsyncBind) else UnitOfWork


@pytest.fixture
async def sa_manager(sa_manager):
    """Disposes the engines at the end of each test, as applications should."""
    async with sa_manager:
        yield sa_manager


@pytest.fixture(params=["sync", "async"])
async def file_bind(request, tmp_path):
    """A bind on a SQLite file, for tests needing several connections."""
    if request.param == "async":
        config = SQLAlchemyConfig(
            engine_url=f"sqlite+aiosqlite:///{tmp_path}/test.db", async_engine=True
        )
    else:
        config = SQLAlchemyConfig(engine_url=f"sqlite:///{tmp_path}/test.db")
    manager = SQLAlchemyBindManager({"default": config})
    async with manager:
        yield manager.get_binds()["default"]


@pytest.fixture
def count_rows(sa_bind, model_class, sync_async_cm_wrapper, sync_async_wrapper):
    async def count() -> int:
        return await _count_rows(
            sa_bind, model_class, sync_async_cm_wrapper, sync_async_wrapper
        )

    return count


@pytest.fixture
def calls() -> list:
    return []


@pytest.fixture
def recorder(calls, as_hook):
    """Builds hooks appending `name` to `calls`."""

    def build(name):
        return as_hook(lambda: calls.append(name))

    return build


@pytest.fixture
def as_hook(sa_bind):
    """
    Turns a function into a hook for the class under test: the function
    itself for sync binds, an `async def` calling it for async binds.
    Hooks that need to await must be written as `async def` instead.
    """

    def wrap(function: Callable[[], object]):
        if not isinstance(sa_bind, SQLAlchemyAsyncBind):
            return function

        async def hook() -> None:
            function()

        return hook

    return wrap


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

    async def __call__(self, tx, during=None) -> None:
        """
        Starts an operation of `tx` and returns once it has started. The
        operation lasts until `release()`, then it runs the `async def`
        function `during`, if any, and ends.
        """
        if self._in_thread:
            await self._start_in_thread(tx, during)
        else:
            await self._start_in_task(tx, during)

    async def _start_in_task(self, tx, during) -> None:
        entered = asyncio.Event()

        async def hold() -> None:
            async with self._cm_wrapper(tx._operation()):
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

    async def _start_in_thread(self, tx, during) -> None:
        entered = threading.Event()

        def hold() -> None:
            with tx._operation():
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


class HeldEvent:
    """Holds the first `name` event of the engine of `bind` until `release()`."""

    def __init__(self, bind, name: str) -> None:
        self._is_async = isinstance(bind, SQLAlchemyAsyncBind)
        self._loop = asyncio.get_running_loop()
        self._started = asyncio.Event()
        self._release_task = asyncio.Event()
        self._release_thread = threading.Event()
        engine = bind.engine.sync_engine if self._is_async else bind.engine
        event.listen(engine, name, self._hold, once=True)

    def _hold(self, *args) -> None:
        self._loop.call_soon_threadsafe(self._started.set)
        if self._is_async:
            await_only(asyncio.wait_for(self._release_task.wait(), TIMEOUT))
        else:
            assert self._release_thread.wait(TIMEOUT)

    async def wait_started(self) -> None:
        async with asyncio.timeout(TIMEOUT):
            await self._started.wait()

    def release(self) -> None:
        self._release_task.set()
        self._release_thread.set()


@pytest.fixture
def run_elsewhere(file_bind):
    """
    Runs a coroutine in a child task or, for sync binds, in a worker thread.
    """
    with ThreadPoolExecutor() as executor:

        def run(coroutine) -> asyncio.Future:
            if isinstance(file_bind, SQLAlchemyAsyncBind):
                return asyncio.create_task(coroutine)
            return asyncio.wrap_future(executor.submit(_run_sync, coroutine))

        yield run
