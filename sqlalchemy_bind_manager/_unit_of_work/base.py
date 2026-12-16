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

import copy
from abc import ABC
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import ClassVar, Generic, Self, TypeVar

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind, SQLAlchemyBind
from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    NoActiveTransactionError,
    ReadOnlyTransactionError,
    UnsupportedBindError,
)

BIND = TypeVar("BIND", SQLAlchemyBind, SQLAlchemyAsyncBind)
SESSION = TypeVar("SESSION", Session, AsyncSession)

_READ_ONLY_MESSAGE = (
    "{} refused in a read-only transaction: "
    "use transaction() without read_only=True to write."
)


def _refuse_pending_changes(
    session: Session, flush_context: object, instances: object
) -> None:
    # Setting an attribute to the value it already has marks the model as
    # dirty, so `is_modified()` tells real changes apart.
    if (
        session.new
        or session.deleted
        or any(session.is_modified(obj) for obj in session.dirty)
    ):
        raise ReadOnlyTransactionError(
            _READ_ONLY_MESSAGE.format("A flush with changes")
        )


def _refuse_write_statements(state: ORMExecuteState) -> None:
    if state.is_insert or state.is_update or state.is_delete:
        raise ReadOnlyTransactionError(_READ_ONLY_MESSAGE.format("A write statement"))


def refuse_writes(session: Session) -> None:
    """
    Makes the session raise when it is about to write.

    The listeners are registered on this session only.

    :param session: the session of a read-only transaction,
        `session.sync_session` for async sessions
    :raises ReadOnlyTransactionError: later, when the session flushes
        changes or executes an insert, update or delete statement
    """
    event.listen(session, "before_flush", _refuse_pending_changes)
    event.listen(session, "do_orm_execute", _refuse_write_statements)


class BaseUnitOfWork(Generic[BIND, SESSION], ABC):
    _bind_class: ClassVar[type]
    _bind: BIND
    _session: SESSION | None

    def __init__(self, binds: Sequence[BIND]) -> None:
        """
        :param binds: a sequence containing exactly one bind
        :raises InvalidConfigError: if `binds` is not a sequence with exactly one bind
        :raises UnsupportedBindError: if the bind is of the wrong kind (sync/async)
        """
        if not isinstance(binds, Sequence) or len(binds) != 1:
            raise InvalidConfigError(
                "Pass a sequence containing exactly one bind, e.g. [bind]."
            )
        bind = binds[0]
        if not isinstance(bind, SQLAlchemyBind | SQLAlchemyAsyncBind):
            raise InvalidConfigError(
                "Pass a bind obtained from the bind manager, "
                "using get_sync_bind() or get_async_bind()."
            )
        if not isinstance(bind, self._bind_class):
            raise UnsupportedBindError(
                f"{type(self).__name__} requires a {self._bind_class.__name__}: "
                "use get_sync_bind() for UnitOfWork and get_async_bind() "
                "for AsyncUnitOfWork."
            )
        self._bind = bind
        self._session = None
        # Identity shared by a unit of work and its copies
        self._key = object()

    @property
    def session(self) -> SESSION:
        """
        :return: the session of the active transaction
        :raises NoActiveTransactionError: outside of a transaction
        """
        if self._session is None:
            raise NoActiveTransactionError(
                "No active transaction: use the object yielded by transaction()."
            )
        return self._session

    @contextmanager
    def _activate(self, session: SESSION) -> Iterator[Self]:
        """
        Yields a shallow copy holding the session, so the caller's object
        is never mutated and the copy is inactive again after the block.
        """
        active = copy.copy(self)
        active._session = session
        try:
            yield active
        finally:
            active._session = None
