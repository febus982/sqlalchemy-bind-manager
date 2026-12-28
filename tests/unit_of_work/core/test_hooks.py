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

import pytest
from sqlalchemy.exc import IntegrityError

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager.exceptions import (
    AfterCommitHookError,
    NoActiveTransactionError,
    ReadOnlyTransactionError,
)

from .helpers import TIMEOUT, new_uow, session_of


def _raiser(error: BaseException):
    def raise_it() -> None:
        raise error

    return raise_it


async def test_run_in_order_after_the_commit(
    sa_bind,
    uow_class,
    model_class,
    calls,
    recorder,
    count_rows,
    sync_async_cm_wrapper,
):
    async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as active_uow:
        session_of(active_uow).add(model_class(name="a"))
        active_uow.after_commit(recorder("a"))
        active_uow.after_commit(recorder("b"))
        assert calls == []

    assert calls == ["a", "b"]
    assert await count_rows() == 1


async def test_session_is_closed_and_active_uow_inactive(
    sa_bind, uow_class, calls, as_hook, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as active_uow:
        session = session_of(active_uow)

        def hook() -> None:
            calls.append(session.in_transaction())
            try:
                session_of(active_uow)
            except NoActiveTransactionError as e:
                calls.append(e)

        active_uow.after_commit(as_hook(hook))

    assert calls[0] is False
    assert isinstance(calls[1], NoActiveTransactionError)


async def test_hook_reads_a_committed_model(
    sa_bind,
    uow_class,
    model_class,
    calls,
    as_hook,
    sync_async_cm_wrapper,
    sync_async_wrapper,
):
    async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as active_uow:
        model = model_class(name="a")
        session_of(active_uow).add(model)
        await sync_async_wrapper(session_of(active_uow).flush())
        active_uow.after_commit(as_hook(lambda: calls.append(model.name)))

    assert calls == ["a"]


async def test_hook_opens_a_transaction(
    sa_bind, uow_class, model_class, count_rows, sync_async_cm_wrapper
):
    uow = uow_class([sa_bind])

    async def async_hook() -> None:
        async with uow.transaction() as active_uow:
            session_of(active_uow).add(model_class(name="b"))

    def sync_hook() -> None:
        with uow.transaction() as active_uow:
            session_of(active_uow).add(model_class(name="b"))

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        session_of(active_uow).add(model_class(name="a"))
        active_uow.after_commit(
            async_hook if isinstance(sa_bind, SQLAlchemyAsyncBind) else sync_hook
        )

    assert await count_rows() == 2


async def test_not_run_when_the_block_raises(
    sa_bind, uow_class, calls, recorder, sync_async_cm_wrapper
):
    with pytest.raises(ValueError):
        async with sync_async_cm_wrapper(
            uow_class([sa_bind]).transaction()
        ) as active_uow:
            active_uow.after_commit(recorder("a"))
            raise ValueError

    assert calls == []


async def test_not_run_when_the_commit_fails(
    sa_bind, uow_class, model_class, calls, recorder, sync_async_cm_wrapper
):
    with pytest.raises(IntegrityError):
        async with sync_async_cm_wrapper(
            uow_class([sa_bind]).transaction()
        ) as active_uow:
            session_of(active_uow).add(model_class(model_id=1, name="a"))
            session_of(active_uow).add(model_class(model_id=1, name="b"))
            active_uow.after_commit(recorder("a"))

    assert calls == []


async def test_failing_hook(
    sa_bind,
    uow_class,
    model_class,
    calls,
    recorder,
    as_hook,
    count_rows,
    sync_async_cm_wrapper,
):
    error = RuntimeError("failed")

    with pytest.raises(AfterCommitHookError) as raised:
        async with sync_async_cm_wrapper(
            uow_class([sa_bind]).transaction()
        ) as active_uow:
            session_of(active_uow).add(model_class(name="a"))
            active_uow.after_commit(recorder("a"))
            active_uow.after_commit(as_hook(_raiser(error)))
            active_uow.after_commit(recorder("c"))

    assert raised.value.__cause__ is error
    assert calls == ["a"]
    assert await count_rows() == 1


async def test_base_exceptions_are_not_wrapped(
    sa_bind, uow_class, calls, recorder, as_hook, sync_async_cm_wrapper
):
    with pytest.raises(KeyboardInterrupt):
        async with sync_async_cm_wrapper(
            uow_class([sa_bind]).transaction()
        ) as active_uow:
            active_uow.after_commit(as_hook(_raiser(KeyboardInterrupt())))
            active_uow.after_commit(recorder("b"))

    assert calls == []


async def test_cancelled_hook(
    sa_bind, uow_class, model_class, calls, recorder, count_rows
):
    if not isinstance(sa_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only asynchronous hooks can be cancelled")

    started = asyncio.Event()

    async def waiting() -> None:
        started.set()
        await asyncio.Event().wait()

    async def block() -> None:
        async with uow_class([sa_bind]).transaction() as active_uow:
            session_of(active_uow).add(model_class(name="a"))
            active_uow.after_commit(waiting)
            active_uow.after_commit(recorder("b"))

    # Cancel only once the hook runs: a cancellation during the commit would
    # invalidate the in-memory database's only connection, and lose the table.
    task = asyncio.create_task(block())
    async with asyncio.timeout(TIMEOUT):
        await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls == []
    assert await count_rows() == 1


async def test_read_only_refuses_hooks(
    sa_bind, uow_class, calls, recorder, sync_async_cm_wrapper
):
    async with sync_async_cm_wrapper(
        uow_class([sa_bind]).transaction(read_only=True)
    ) as active_uow:
        with pytest.raises(ReadOnlyTransactionError):
            active_uow.after_commit(recorder("a"))

    assert calls == []


async def test_refused_without_a_transaction(
    sa_bind, uow_class, calls, recorder, as_hook, sync_async_cm_wrapper
):
    uow = uow_class([sa_bind])

    with pytest.raises(NoActiveTransactionError):
        uow.after_commit(recorder("a"))

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:

        def refused_in_a_hook() -> None:
            with pytest.raises(NoActiveTransactionError):
                active_uow.after_commit(recorder("b"))
            calls.append("checked")

        active_uow.after_commit(as_hook(refused_in_a_hook))

    assert calls == ["checked"]

    with pytest.raises(NoActiveTransactionError):
        active_uow.after_commit(recorder("c"))


async def test_same_hook_twice(
    sa_bind, uow_class, calls, recorder, sync_async_cm_wrapper
):
    hook = recorder("a")

    async with sync_async_cm_wrapper(uow_class([sa_bind]).transaction()) as active_uow:
        active_uow.after_commit(hook)
        active_uow.after_commit(hook)

    assert calls == ["a", "a"]


async def test_overlapping_transactions_have_their_own_hooks(
    file_bind, calls, sync_async_cm_wrapper
):
    uow = new_uow(file_bind)
    is_async = isinstance(file_bind, SQLAlchemyAsyncBind)
    started = asyncio.Event()
    release = asyncio.Event()

    def hook_for(name):
        if is_async:

            async def async_hook() -> None:
                calls.append(name)

            return async_hook
        return lambda: calls.append(name)

    async def child() -> None:
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            active_uow.after_commit(hook_for("child"))
            started.set()
            async with asyncio.timeout(TIMEOUT):
                await release.wait()

    task = asyncio.create_task(child())
    async with asyncio.timeout(TIMEOUT):
        await started.wait()

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        active_uow.after_commit(hook_for("parent"))

    assert calls == ["parent"]

    release.set()
    async with asyncio.timeout(TIMEOUT):
        await task

    assert calls == ["parent", "child"]


async def test_failing_hook_in_the_transaction_of_a_hook(
    sa_bind, uow_class, sync_async_cm_wrapper
):
    uow = uow_class([sa_bind])
    error = RuntimeError("failed")

    async def async_hook() -> None:
        async with uow.transaction() as active_uow:
            active_uow.after_commit(_async_raiser(error))

    def sync_hook() -> None:
        with uow.transaction() as active_uow:
            active_uow.after_commit(_raiser(error))

    with pytest.raises(AfterCommitHookError) as raised:
        async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
            active_uow.after_commit(
                async_hook if isinstance(sa_bind, SQLAlchemyAsyncBind) else sync_hook
            )

    inner = raised.value.__cause__
    assert isinstance(inner, AfterCommitHookError)
    assert inner.__cause__ is error


def _async_raiser(error: BaseException):
    async def raise_it() -> None:
        raise error

    return raise_it


async def test_sync_hook_on_the_async_class(
    sa_bind, uow_class, calls, count_rows, model_class
):
    if not isinstance(sa_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only the asynchronous class accepts both kinds of hooks")

    async def async_hook() -> None:
        calls.append("async")
        assert await count_rows() == 1

    def sync_hook() -> None:
        calls.append("sync")

    async with uow_class([sa_bind]).transaction() as active_uow:
        session_of(active_uow).add(model_class(name="a"))
        active_uow.after_commit(sync_hook)
        active_uow.after_commit(async_hook)
        active_uow.after_commit(lambda: async_hook())
        active_uow.after_commit(sync_hook)
        assert calls == []

    assert calls == ["sync", "async", "async", "sync"]


async def test_failing_sync_hook_on_the_async_class(
    sa_bind, uow_class, calls, count_rows, model_class
):
    if not isinstance(sa_bind, SQLAlchemyAsyncBind):
        pytest.skip("Only the asynchronous class accepts both kinds of hooks")

    error = RuntimeError("failed")
    with pytest.raises(AfterCommitHookError) as raised:
        async with uow_class([sa_bind]).transaction() as active_uow:
            session_of(active_uow).add(model_class(name="a"))
            active_uow.after_commit(_raiser(error))
            active_uow.after_commit(lambda: calls.append("not run"))

    assert raised.value.__cause__ is error
    assert calls == []
    assert await count_rows() == 1
