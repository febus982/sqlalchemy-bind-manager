#  Copyright (c) 2022 Federico Busetti <729029+febus982@users.noreply.github.com>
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
import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only, greenlet_spawn

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.base import (
    BaseUnitOfWork,
    cleanup_errors_as_notes,
    guard_statements,
    hook_errors,
    refuse_lost_transaction,
    refuse_writes,
    track_connection,
)
from sqlalchemy_bind_manager._unit_of_work.guard import OperationGuard


@asynccontextmanager
async def _closing(
    session: AsyncSession, is_last: Callable[[], bool]
) -> AsyncGenerator[None, None]:
    """
    Closes the session when the block ends, if `is_last()`. A close error is
    added to the error of the block as a note, so it can't replace it.
    """
    try:
        yield
    except BaseException as error:
        with cleanup_errors_as_notes(error):
            if is_last():
                await _close(session)
        raise
    if is_last():
        await _close(session)


async def _close(session: AsyncSession) -> None:
    # Shielded from cancellation, as AsyncSession.__aexit__ does
    await asyncio.shield(asyncio.create_task(session.close()))


def _close_in_greenlet(session: Session) -> None:
    """
    As `_close()`, for code called by SQLAlchemy. It takes the sync session: the
    `AsyncSession` may be gone, when only a lazy load still uses the transaction.
    """
    await_only(asyncio.shield(asyncio.create_task(greenlet_spawn(session.close))))


class AsyncUnitOfWork(
    BaseUnitOfWork[
        SQLAlchemyAsyncBind, AsyncSession, Callable[[], Awaitable[None] | None]
    ]
):
    _bind_class = SQLAlchemyAsyncBind
    _is_async = True

    @asynccontextmanager
    async def transaction(
        self, *, read_only: bool = False
    ) -> AsyncGenerator[Self, None]:
        """
        Runs a transaction with its own session.

        Commits when the block exits without errors, unless `read_only` is set.
        Rolls back when the block raises, when the commit fails, when the task
        is cancelled, or when `read_only` is set.

        Hooks registered with `after_commit()` run after the commit, once the
        session is closed.

        In a read-only transaction, flushing changes or executing an insert,
        update or delete statement raises, and so does leaving the block with
        changes that were never flushed.

        :param read_only: roll back instead of committing at the end of the block
        :return: an object of the same class, with an active session
        :raises TransactionAlreadyActiveError: if a transaction of this unit of work
            is already active in the same task or thread
        :raises ReadOnlyTransactionError: if a read-only transaction writes
        :raises ConcurrentSessionError: if the block ends while another task or
            thread is running an operation: the transaction is rolled back
            once it finishes
        :raises PendingRollbackError: if the block caught an error that ended the
            transaction, and not outside a savepoint: nothing is committed
        :raises AfterCommitHookError: if a hook fails: the transaction is committed
        """
        guard = OperationGuard()
        session = self._bind.session_class(close_resets_only=False)
        async with _closing(session, lambda: not guard.in_use):
            await session.begin()
            guard_statements(session.sync_session, guard, _close_in_greenlet)
            track_connection(session.sync_session)
            if read_only:
                refuse_writes(session.sync_session)
            with self._activate(session, guard, read_only=read_only) as active:
                yield active
            if read_only:
                # Raises if there are changes that were never flushed
                await session.flush()
            else:
                await session.run_sync(refuse_lost_transaction)
                await session.commit()
        for hook in active._hooks:
            with hook_errors():
                result = hook()
                if inspect.isawaitable(result):
                    await result

    @asynccontextmanager
    async def use_session(self) -> AsyncGenerator[AsyncSession, None]:
        """
        Yields the session of the active transaction for one operation, under
        the concurrency guard: repositories use it, and so does raw SQL. The
        task that started the operation can nest others, any other one is
        refused until it ends. If the transaction ended meanwhile, the last
        operation to end closes the session. Starting and ending a savepoint
        are operations too.

        Never `yield` inside the block: the operation would stay in use
        while the generator is paused.

        :return: the session of the active transaction
        :raises NoActiveTransactionError: outside of a transaction
        :raises ConcurrentSessionError: if another task is running an
            operation of this transaction
        """
        session, guard = self._enter_operation()
        async with _closing(session, guard.leave):
            yield session

    @asynccontextmanager
    async def savepoint(self) -> AsyncGenerator[None, None]:
        """
        Runs a block in a savepoint, so a failure undoes only its changes.

        The block exits with the savepoint released, and its changes are kept
        until the transaction commits. If the block raises, or flushing its
        remaining changes fails, the savepoint is rolled back and the hooks
        registered inside it are discarded, those of nested savepoints
        included. The outer transaction stays usable and the unit of work stays in use
        inside the block. Models changed inside a savepoint that rolls back
        are expired.

        The caller must catch the exception **outside** the block. Catching an
        error that ended the savepoint inside it, such as a failed flush, leaves
        the savepoint rolled back, so the block raises `PendingRollbackError`
        when it exits.

        Entering the block flushes the changes already pending. If that flush
        fails, the outer transaction is lost, even if the caller catches the
        error outside the block.

        Cancelling a task, or a timeout, while a statement is running loses
        the outer transaction too: the connection is invalidated, and the
        outer block raises `PendingRollbackError` when it exits. Cancelling
        between statements is safe.

        If another task is using the session, starting the block raises, and
        the transaction stays usable. If the block ends while another task is
        using the session, the savepoint can't be rolled back, so the whole
        transaction is over: the unit of work can't be used any more, and nothing is
        committed, even if the caller catches the exception.

        Wait for child tasks before leaving the transaction block: a
        savepoint they still have open is committed with it, and is not rolled
        back if its block raises afterwards.

        Savepoints can be nested, and are allowed in read-only transactions.

        :raises NoActiveTransactionError: outside of a transaction, or if the
            transaction ended before the savepoint
        :raises ConcurrentSessionError: if the block starts or ends while
            another task is running an operation of this transaction
        """
        # Holds `session.begin_nested()`, so that its exit can be skipped when the
        # session is in use
        savepoint = AsyncExitStack()
        with self._discard_hooks_on_failure():
            session, guard = self._enter_operation()
            async with _closing(session, guard.leave):
                nested = await savepoint.enter_async_context(session.begin_nested())
            try:
                yield
            except BaseException:
                if self._enter_savepoint_end(guard, failing=True):
                    async with _closing(session, guard.leave), savepoint:
                        raise
                raise
            self._enter_savepoint_end(guard, failing=False)
            async with _closing(session, guard.leave), savepoint:
                # Leaving begin_nested() is not enough: after a swallowed flush
                # error it exits cleanly although it rolled the savepoint back
                await session.run_sync(refuse_lost_transaction)
                await nested.commit()
