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
from sqlalchemy.pool import AsyncAdaptedQueuePool
from sqlalchemy.util import await_only

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from tests.conftest import _run_sync

from .helpers import TIMEOUT
from .helpers import count_rows as _count_rows


@pytest.fixture(params=["sync", "async"])
async def file_bind(request, tmp_path):
    """A bind on a SQLite file, for tests needing several connections."""
    if request.param == "async":
        config = SQLAlchemyConfig(
            engine_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
            # The default pool for files only since SQLAlchemy 2.0.38
            engine_options={"poolclass": AsyncAdaptedQueuePool},
            async_engine=True,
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
