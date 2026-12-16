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

import pytest

from sqlalchemy_bind_manager._unit_of_work.guard import OperationGuard
from sqlalchemy_bind_manager.exceptions import (
    ConcurrentSessionError,
    NoActiveTransactionError,
)

from .helpers import TIMEOUT


@pytest.fixture
def uow(sa_bind, uow_class):
    return uow_class([sa_bind])


async def test_second_owner_is_refused(uow, hold_operation, sync_async_cm_wrapper):
    with pytest.raises(ConcurrentSessionError):
        async with sync_async_cm_wrapper(uow.transaction()) as tx:
            await hold_operation(tx)
            with tx._operation():
                pass  # pragma: no cover


async def test_operations_are_reentrant(uow, sync_async_cm_wrapper):
    async def child(tx):
        with tx._operation():
            pass  # pragma: no cover

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        with tx._operation():
            with tx._operation():
                pass
            # Leaving the inner operation must not release the outer one
            with pytest.raises(ConcurrentSessionError):
                await asyncio.create_task(child(tx))


async def test_sequential_children(uow, sync_async_cm_wrapper):
    async def child(tx):
        with tx._operation():
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        await asyncio.create_task(child(tx))
        await asyncio.create_task(child(tx))
        with tx._operation():
            pass


async def test_failed_operation_releases_the_guard(uow, sync_async_cm_wrapper):
    async def child(tx):
        with tx._operation():
            pass

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        with pytest.raises(ValueError):
            with tx._operation():
                raise ValueError
        await asyncio.create_task(child(tx))


async def test_cancelled_operation_releases_the_guard(uow, sync_async_cm_wrapper):
    started = asyncio.Event()

    async def child(tx):
        with tx._operation():
            started.set()
            await asyncio.Event().wait()

    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        task = asyncio.create_task(child(tx))
        async with asyncio.timeout(TIMEOUT):
            await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with tx._operation():
            pass


async def test_refused_without_a_transaction(uow, sync_async_cm_wrapper):
    with pytest.raises(NoActiveTransactionError):
        uow._operation()
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        pass
    with pytest.raises(NoActiveTransactionError):
        with tx._operation():
            pass  # pragma: no cover


async def test_close_records_a_running_operation(
    uow, hold_operation, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        await hold_operation(tx)
    assert tx._guard.in_use
    # The fixture ends the operation after the block, which must not raise


async def test_close_records_no_running_operation(uow, sync_async_cm_wrapper):
    async with sync_async_cm_wrapper(uow.transaction()) as tx:
        with tx._operation():
            pass
    assert not tx._guard.in_use


def test_leaving_an_operation_while_the_lock_is_held_by_the_same_thread():
    # Allocating the error can finalise an abandoned generator suspended in
    # an operation of this guard, which leaves it while the lock is held.
    guard = OperationGuard()

    def leave_with_the_lock_held() -> None:
        operation = guard.operation()
        operation.__enter__()
        with guard._lock:
            operation.__exit__(None, None, None)

    thread = threading.Thread(target=leave_with_the_lock_held, daemon=True)
    thread.start()
    thread.join(TIMEOUT)
    assert not thread.is_alive()
