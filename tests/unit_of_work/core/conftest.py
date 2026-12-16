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


@pytest.fixture(params=["task", "thread"])
async def hold_operation(request):
    """
    Returns an async function starting an operation of `tx` in a child task
    or in a worker thread, and returning once it has started. The operation
    lasts until the end of the test, which releases it and awaits it, so an
    error in it fails the test. `release()` does it earlier.
    """
    running = []
    release_task = asyncio.Event()
    release_thread = threading.Event()

    async def start_in_task(tx) -> None:
        entered = asyncio.Event()

        async def hold() -> None:
            with tx._operation():
                entered.set()
                await release_task.wait()

        task = asyncio.create_task(hold())
        running.append(task)
        waiter = asyncio.create_task(entered.wait())
        async with asyncio.timeout(TIMEOUT):
            await asyncio.wait([task, waiter], return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if not entered.is_set():
            await task  # Raises the error that stopped it

    async def start_in_thread(tx) -> None:
        entered = threading.Event()

        def hold() -> None:
            with tx._operation():
                entered.set()
                release_thread.wait(TIMEOUT)

        future = executor.submit(hold)
        running.append(asyncio.wrap_future(future))
        # A failure ends the future before `entered` is set
        async with asyncio.timeout(TIMEOUT):
            while not entered.is_set() and not future.done():
                await asyncio.sleep(0.001)
        if not entered.is_set():
            future.result(TIMEOUT)  # Raises the error that stopped it

    async def release() -> None:
        release_task.set()
        release_thread.set()
        async with asyncio.timeout(TIMEOUT):
            await asyncio.gather(*running)

    with ThreadPoolExecutor() as executor:
        start = start_in_task if request.param == "task" else start_in_thread
        start.release = release
        yield start
        await release()
