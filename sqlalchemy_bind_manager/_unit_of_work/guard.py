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
import weakref
from collections.abc import Callable

from sqlalchemy_bind_manager.exceptions import (
    ConcurrentSessionError,
    NoActiveTransactionError,
)

NO_TRANSACTION_MESSAGE = (
    "No active transaction: use the object yielded by transaction()."
)


def current_owner() -> object:
    try:
        task = asyncio.current_task()
    except RuntimeError:  # No running loop
        task = None
    # Several tasks can share a thread, even when using the sync class
    return task or threading.current_thread()


class OperationGuard:
    """
    Records the task or thread running an operation, so that another one
    can't use the same transaction at the same time.
    """

    def __init__(self) -> None:
        # Held only while the fields change, never during an operation.
        # Reentrant: leaving an operation can run while this thread holds it,
        # when a garbage collection finalises an abandoned operation.
        self._lock = threading.RLock()
        self._owner: object | None = None
        self._depth = 0
        self._closed = False
        # The task or thread that ended the block, if it still uses the session.
        # Weak: the error of a failed task references this guard.
        self._closer: Callable[[], object | None] = lambda: None
        self.in_use = False

    def enter(self) -> None:
        """
        Starts an operation. The owner can nest operations.

        :raises NoActiveTransactionError: once the guard is closed
        :raises ConcurrentSessionError: if another task or thread is inside
        """
        owner = current_owner()
        with self._lock:
            if self._closed:
                raise NoActiveTransactionError(NO_TRANSACTION_MESSAGE)
            if self._depth and self._owner is not owner:
                raise ConcurrentSessionError(
                    "Another task or thread is using this transaction: run its "
                    "operations one at a time, or open a transaction for each task."
                )
            self._owner = owner
            self._depth += 1

    def enter_statement(self) -> bool:
        """
        Starts an operation for one statement, unless the caller can already
        use the session: it is inside an operation, or it ended the block and
        is flushing before the commit.

        :return: True if the caller must leave the operation it started
        :raises NoActiveTransactionError: once the guard is closed
        :raises ConcurrentSessionError: if another task or thread is inside
        """
        with self._lock:
            user = self._owner if self._depth else self._closer()
            if user is current_owner():
                return False
            self.enter()
            return True

    def enter_or_close(self) -> bool:
        """
        Starts an operation, or closes the guard if another task or thread is
        inside: `in_use` is then True, so its last operation closes the session.

        :return: False if the guard is closed: the caller must not touch the
            session
        """
        owner = current_owner()
        with self._lock:
            if self._closed:
                return False
            # Creating an object here, even an exception, can trigger a garbage
            # collection that finalises the other operation before `in_use` is set.
            if self._depth and self._owner is not owner:
                self._closed = self.in_use = True
                return False
            self._owner = owner
            self._depth += 1
            return True

    def leave(self) -> bool:
        """
        Ends an operation, whoever calls it: a generator can be finalised by
        another task.

        :return: True if the caller must close the session, because it is the
            last operation of a transaction that ended while it was running
        """
        with self._lock:
            self._depth -= 1
            if self._depth:
                return False
            self._owner = None
            return self.in_use

    def close(self) -> None:
        """
        Refuses later operations, and records in `in_use` whether another
        task or thread is inside one. Closing again changes nothing.
        """
        owner = current_owner()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.in_use = self._depth > 0 and self._owner is not owner
            if not self.in_use:
                self._closer = weakref.ref(owner)

    def fail_if_in_use(self) -> None:
        """
        :raises ConcurrentSessionError: if the guard was closed while another
            task or thread was inside
        """
        if self.in_use:
            raise ConcurrentSessionError(
                "Another task or thread was still using the transaction, which is "
                "rolled back once it finishes: wait for it before leaving the block."
            )
