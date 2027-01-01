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

import copy
import inspect
from abc import ABC
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, ClassVar, Generic, Self, TypeVar

from sqlalchemy import Connection, Result, event, select
from sqlalchemy.exc import DBAPIError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, SessionTransaction

from sqlalchemy_bind_manager._bind_manager import (
    DATABASE_ERROR_KEY,
    ROLLED_BACK_KEY,
    SQLAlchemyAsyncBind,
    SQLAlchemyBind,
)
from sqlalchemy_bind_manager._unit_of_work.guard import (
    NO_TRANSACTION_MESSAGE,
    OperationGuard,
    current_owner,
)
from sqlalchemy_bind_manager.exceptions import (
    AfterCommitHookError,
    InvalidConfigError,
    NoActiveTransactionError,
    ReadOnlyTransactionError,
    TransactionAlreadyActiveError,
    UnsupportedBindError,
)

BIND = TypeVar("BIND", SQLAlchemyBind, SQLAlchemyAsyncBind)
SESSION = TypeVar("SESSION", Session, AsyncSession)
HOOK = TypeVar("HOOK", bound=Callable[[], object])

_READ_ONLY_MESSAGE = (
    "{} are not allowed in a read-only transaction: "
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
        raise ReadOnlyTransactionError(_READ_ONLY_MESSAGE.format("Unsaved changes"))


def _refuse_write_statements(state: ORMExecuteState) -> None:
    if state.is_insert or state.is_update or state.is_delete:
        raise ReadOnlyTransactionError(_READ_ONLY_MESSAGE.format("Write statements"))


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


def guard_statements(
    session: Session, guard: OperationGuard, close: Callable[[Session], None]
) -> None:
    """
    Runs each statement of the session as an operation of the guard. It covers
    those that don't go through `use_session()`, such as lazy loads.

    :param session: the session of the transaction, `session.sync_session`
        for async sessions
    :param close: closes the session, if the transaction ended meanwhile
    """

    # Receives the session as an argument, so the two don't reference each other
    def run_as_operation(state: ORMExecuteState) -> Result[Any] | None:
        if state.is_relationship_load:
            # Before 2.1, having a listener is enough for SQLAlchemy to pass the
            # `yield_per` of a streamed statement to its `selectinload()` queries,
            # which refuse it (sqlalchemy#13301)
            state.update_execution_options(yield_per=None)
        if not guard.enter_statement():
            return None
        with closing(guard.leave, lambda: close(state.session)):
            result = state.invoke_statement()
            # Only a SELECT has `lazy_loaded_from`: reading it raises for others
            if state.is_select and (
                state.lazy_loaded_from is not None or state.is_column_load
            ):
                # Reads all the rows of a lazy load now, because the session may
                # close with the block. Other statements may stream their result,
                # or can't read it yet: `selectinload()` calls `unique()` first.
                result = result.freeze()()
            return result

    event.listen(session, "do_orm_execute", run_as_operation)


_CONNECTION_KEY = "sqlalchemy_bind_manager.connection"


def _track_connection(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    # Also runs for savepoints: starting one proves that the transaction works,
    # but not that it is the one that the block started
    connection.info.pop(DATABASE_ERROR_KEY, None)
    if not transaction.nested:
        connection.info.pop(ROLLED_BACK_KEY, None)
    session.info[_CONNECTION_KEY] = connection


def track_connection(session: Session) -> None:
    """
    Records the connection of the session, for `refuse_lost_transaction()`.

    :param session: the session of the transaction, `session.sync_session`
        for async sessions
    """
    event.listen(session, "after_begin", _track_connection)


def refuse_lost_transaction(session: Session) -> None:
    """
    Raises if the database can't commit the transaction, because of an error that
    the caller caught. PostgreSQL turns the commit of a failed transaction into a
    rollback and reports no error. MySQL rolls back after a deadlock, and commits
    only what follows.

    The transaction is tested with a query, only if the database reported an error.
    After a deadlock on MySQL, it raises without a query.

    :param session: the session of the transaction, `session.sync_session`
        for async sessions
    :raises PendingRollbackError: if the transaction refuses the query
    """
    connection: Connection | None = session.info.get(_CONNECTION_KEY)
    # After a failed flush, or without a connection, committing already raises
    if (
        connection is None
        or not session.is_active
        or connection.closed
        or connection.invalidated
    ):
        return
    if ROLLED_BACK_KEY in connection.info:
        raise PendingRollbackError(
            "The database rolled back the transaction because of a deadlock, and the "
            "error was caught: nothing can be committed. A savepoint() can't recover "
            "from a deadlock: let the error leave the transaction, and run it again."
        )
    if not connection.info.pop(DATABASE_ERROR_KEY, False):
        return
    try:
        connection.execute(select(1))
    except DBAPIError as error:
        raise PendingRollbackError(
            "An error of the database was caught, and it ended the transaction: "
            "nothing can be committed. To continue after an error, run the call in "
            "a savepoint() and catch the error outside it."
        ) from error


@dataclass
class _Marker:
    """
    Records that a transaction is active. It only holds the `_key` of its
    unit of work, never a session or a unit of work.
    """

    key: object
    # The task or thread that opened the transaction, None once it is over
    owner: object | None


_markers: ContextVar[tuple[_Marker, ...]] = ContextVar("_markers", default=())


def _enter_marker(key: object) -> _Marker:
    owner = current_owner()
    markers = tuple(m for m in _markers.get() if m.owner is not None)
    if any(m.key is key and m.owner is owner for m in markers):
        raise TransactionAlreadyActiveError(
            "A transaction of this unit of work is already active: pass the "
            "object yielded by transaction() down and use it directly, or "
            "create a second unit of work for an independent transaction."
        )
    marker = _Marker(key, owner)
    _markers.set((*markers, marker))
    return marker


def _exit_marker(marker: _Marker) -> None:
    # No ContextVar reset token: the exit can run in another context, where
    # resetting it raises. Inactive markers are dropped by the next call.
    marker.owner = None
    _markers.set(tuple(m for m in _markers.get() if m.owner is not None))


@contextmanager
def hook_errors() -> Generator[None, None, None]:
    """
    Turns the errors of an after-commit hook into `AfterCommitHookError`.
    Only `Exception` is caught: cancellation and interrupts go through.
    """
    try:
        yield
    except Exception as e:
        raise AfterCommitHookError(
            "An after-commit hook failed. "
            "The transaction was committed: do not retry it."
        ) from e


@contextmanager
def cleanup_errors_as_notes(error: BaseException) -> Generator[None, None, None]:
    """
    Adds an error of the cleanup to `error` as a note, so it can't replace it.
    Only `Exception` is caught: cancellation and interrupts go through.
    """
    try:
        yield
    except Exception as cleanup:
        error.add_note(f"Ending the session also failed: {cleanup!r}")


@contextmanager
def closing(
    is_last: Callable[[], bool], close: Callable[[], None]
) -> Generator[None, None, None]:
    """
    Calls `close()` when the block ends, if `is_last()`. A close error is
    added to the error of the block as a note, so it can't replace it.
    """
    try:
        yield
    except BaseException as error:
        with cleanup_errors_as_notes(error):
            if is_last():
                close()
        raise
    if is_last():
        close()


class SlotBase:
    """
    What the unit of work needs to know about a repository slot, to check it
    when a class is created. `RepositorySlot` implements the rest.
    """

    is_async: bool
    name: str

    def __set_name__(self, owner: type, name: str) -> None:
        # Only stores the name: Python 3.11 wraps errors raised here in a
        # RuntimeError, so the checks are in `__init_subclass__`.
        self.name = name


def _reserved_names(cls: type) -> set[str]:
    """
    The names used by the library's own unit of work classes, private ones
    included, so that a slot can't replace them.
    """
    names: set[str] = set()
    for klass in cls.__mro__:
        if klass.__module__.startswith("sqlalchemy_bind_manager."):
            # Not `klass.__annotations__`: Python 3.14 evaluates them lazily
            names.update(dir(klass), inspect.get_annotations(klass))
    return names


class BaseUnitOfWork(Generic[BIND, SESSION, HOOK], ABC):
    _bind_class: ClassVar[type]
    _is_async: ClassVar[bool]
    _bind: BIND
    _active_session: SESSION | None
    _hooks: list[HOOK]
    _read_only: bool
    _guard: OperationGuard | None
    _key: object
    _repositories: dict[SlotBase, object]

    def __init_subclass__(cls, **kwargs: object) -> None:
        """
        Checks the repository slots declared on the class.

        :raises TypeError: if a slot is of the wrong kind (sync/async), or
            uses the name of a unit of work member
        """
        super().__init_subclass__(**kwargs)
        reserved = _reserved_names(cls)
        for name, value in vars(cls).items():
            if not isinstance(value, SlotBase):
                continue
            if value.is_async is not cls._is_async:
                expected = "async_repository()" if cls._is_async else "repository()"
                raise TypeError(
                    f"{cls.__name__}.{name} is a slot of the wrong kind: "
                    f"use {expected} on {cls.__name__}."
                )
            if name in reserved:
                raise TypeError(
                    f"{cls.__name__}.{name} is a slot named like a member of "
                    "the unit of work: choose another name."
                )

    def __init__(self, binds: Sequence[BIND]) -> None:
        """
        :param binds: a sequence containing exactly one bind
        :raises InvalidConfigError: if `binds` is not a sequence with exactly one bind
        :raises UnsupportedBindError: if the bind is of the wrong kind (sync/async)
        """
        if not isinstance(binds, Sequence) or not binds:
            raise InvalidConfigError(
                "Pass a sequence containing exactly one bind, e.g. [bind]."
            )
        if len(binds) > 1:
            raise InvalidConfigError(
                "Several binds can't be committed atomically, because two-phase commit "
                "is not supported yet. Create a unit of work for each bind."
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
        self._set_bind(bind)

    def _set_bind(self, bind: BIND) -> None:
        """
        Sets the state of a unit of work with no active transaction.
        The testing module calls it on objects that skip `__init__`.
        """
        self._bind = bind
        self._active_session = None
        self._hooks = []
        self._read_only = False
        self._guard = None
        # Identity shared by a unit of work and its copies
        self._key = object()
        self._repositories = {}

    def _enter_operation(self) -> tuple[SESSION, OperationGuard]:
        """
        Starts an operation, which `use_session()` runs in a context manager.

        :raises NoActiveTransactionError: outside of a transaction
        :raises ConcurrentSessionError: if another task or thread is running
            an operation of this transaction
        """
        # Read first: the end of the block sets the session to None
        session, guard = self._active_session, self._guard
        if session is None or guard is None:
            raise NoActiveTransactionError(NO_TRANSACTION_MESSAGE)
        guard.enter()
        return session, guard

    def _enter_savepoint_end(self, guard: OperationGuard, *, failing: bool) -> bool:
        """
        Starts the operation that ends a savepoint. If another task or thread
        is running one, the savepoint can't be rolled back, so the whole
        transaction is over.

        :param failing: the block raised, so its own exception must propagate
        :return: False if `failing` and the transaction is over: the session
            must not be touched
        :raises ConcurrentSessionError: if the transaction is over because it
            was in use, unless `failing`
        :raises NoActiveTransactionError: if the transaction ended before the
            savepoint, unless `failing`
        """
        if guard.enter_or_close():
            return True
        self._active_session = None
        if failing:
            return False
        guard.fail_if_in_use()
        raise NoActiveTransactionError(NO_TRANSACTION_MESSAGE)

    def after_commit(self, hook: HOOK) -> None:
        """
        Registers a hook to run once the transaction is committed, after its
        session is closed. Hooks run in registration order, and the same hook
        registered twice runs twice. They are not run if the transaction
        fails, and a failing hook stops the following ones.

        :param hook: a function taking no arguments; for `AsyncUnitOfWork`,
            either a synchronous function returning `None` or a function
            returning an awaitable. Synchronous hooks run in the event loop
            and should not block.
        :raises NoActiveTransactionError: outside of a transaction
        :raises ReadOnlyTransactionError: in a read-only transaction
        """
        if self._active_session is None:
            raise NoActiveTransactionError(NO_TRANSACTION_MESSAGE)
        if self._read_only:
            raise ReadOnlyTransactionError(
                _READ_ONLY_MESSAGE.format("After-commit hooks")
            )
        self._hooks.append(hook)

    @contextmanager
    def _discard_hooks_on_failure(self) -> Generator[None, None, None]:
        """
        Deletes the hooks registered inside the block if it raises, those of
        nested blocks included, even if they succeeded.
        """
        kept = len(self._hooks)
        try:
            yield
        except BaseException:
            del self._hooks[kept:]
            raise

    @contextmanager
    def _activate(
        self, session: SESSION, guard: OperationGuard, *, read_only: bool
    ) -> Generator[Self, None, None]:
        """
        Yields a shallow copy holding the session, so the caller's object
        is never mutated and the copy is inactive again after the block.

        :raises TransactionAlreadyActiveError: if a transaction of this unit
            of work is active in the same task or thread
        :raises ConcurrentSessionError: if the block ends cleanly while
            another task or thread is running an operation
        """
        active = copy.copy(self)
        active._active_session = session
        # Each transaction runs its own hooks, not those of an overlapping one
        active._hooks = []
        active._read_only = read_only
        active._guard = guard
        # Each transaction builds its own repositories
        active._repositories = {}
        # Nothing may fail between entering the marker and the try
        marker = _enter_marker(self._key)
        try:
            yield active
        finally:
            active._active_session = None
            guard.close()
            _exit_marker(marker)
        guard.fail_if_in_use()
