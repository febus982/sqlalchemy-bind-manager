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

"""
Fake units of work, to test application code without a database and without
patching. The runtime package never imports this module.

    fake = FakeUnitOfWork(AppUnitOfWork)
    fake.repos.books.get.return_value = BookModel(book_id=1)

    await CreateOrder(fake.uow)(book_id=1)

    fake.repos.orders.save.assert_awaited_once()
    assert fake.commits == 1
"""

import functools
import inspect
from types import SimpleNamespace
from typing import Any, Generic, NoReturn, TypeVar
from unittest.mock import create_autospec

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from sqlalchemy_bind_manager._repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager._unit_of_work import AsyncUnitOfWork, UnitOfWork
from sqlalchemy_bind_manager._unit_of_work.base import BaseUnitOfWork
from sqlalchemy_bind_manager._unit_of_work.guard import NO_TRANSACTION_MESSAGE
from sqlalchemy_bind_manager._wiring import RepositorySlot
from sqlalchemy_bind_manager.exceptions import NoActiveTransactionError

__all__ = ["FakeUnitOfWork", "mock_repository"]

U = TypeVar("U", bound=UnitOfWork | AsyncUnitOfWork)


class _Counts:
    commits = 0
    rollbacks = 0

    def end(self, *, committed: bool) -> None:
        if committed:
            self.commits += 1
        else:
            self.rollbacks += 1


class _Session(Session):
    """A session with no database, recording how its transaction ended."""

    def __init__(self, counts: _Counts, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._fake_counts = counts
        self._fake_committed = False

    def commit(self) -> None:
        super().commit()
        self._fake_committed = True

    def close(self) -> None:
        super().close()
        self._fake_counts.end(committed=self._fake_committed)


class _AsyncSession(AsyncSession):
    """An async session with no database, recording how its transaction ended."""

    def __init__(self, counts: _Counts, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._fake_counts = counts
        self._fake_committed = False

    async def commit(self) -> None:
        await super().commit()
        self._fake_committed = True

    async def close(self) -> None:
        await super().close()
        self._fake_counts.end(committed=self._fake_committed)


def _no_session(self: BaseUnitOfWork[Any, Any, Any]) -> NoReturn:
    """Replaces `use_session()`: a fake has no session to give."""
    if self._active_session is None:
        raise NoActiveTransactionError(NO_TRANSACTION_MESSAGE)
    raise NotImplementedError(
        "A fake unit of work has no session: test the code that uses "
        "use_session() with the real unit of work and a test database."
    )


def _first_argument(*args: Any, **kwargs: Any) -> Any:
    # The autospec already checked the call against the method's signature
    return args[0] if args else next(iter(kwargs.values()))


def mock_repository(
    repository_class: type[SQLAlchemyRepository[Any]]
    | type[SQLAlchemyAsyncRepository[Any]],
) -> Any:
    """
    Builds a mock of a repository, with the signatures of its class: a
    misspelled method or a wrong call signature raises, and async methods
    return awaitables. `save()` and `save_many()` return what they were
    given, and every other return value is set by the test.

    Use it for code that receives a repository, such as one built with a
    bind. The fake units of work use the same mocks for their slots.

    :param repository_class: `SQLAlchemyRepository`,
        `SQLAlchemyAsyncRepository`, or a subclass of either
    :return: the mock, typed as `Any` so that mock attributes type check
    :raises TypeError: if `repository_class` is not a repository class
    """
    if not (
        isinstance(repository_class, type)
        and issubclass(
            repository_class, SQLAlchemyRepository | SQLAlchemyAsyncRepository
        )
    ):
        raise TypeError(
            "mock_repository() requires SQLAlchemyRepository, "
            f"SQLAlchemyAsyncRepository or a subclass, got {repository_class!r}."
        )
    mock = create_autospec(repository_class, instance=True)
    mock.save.side_effect = _first_argument
    mock.save_many.side_effect = lambda *a, **kw: list(_first_argument(*a, **kw))
    return mock


def _slots(uow_class: type) -> dict[str, RepositorySlot[Any]]:
    """The repository slots of a class, inherited ones included."""
    slots = {}
    for name in dir(uow_class):
        value = inspect.getattr_static(uow_class, name)
        if isinstance(value, RepositorySlot):
            slots[name] = value
    return slots


class _Repositories:
    """
    `fake.repos`: the stand-ins, as attributes named like the slots. Every
    attribute but dunders is a slot name, so a slot can't be shadowed.
    """

    __slots__ = ("_fake",)

    def __init__(self, fake: "FakeUnitOfWork[Any]") -> None:
        object.__setattr__(self, "_fake", fake)

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            return object.__getattribute__(self, name)
        fake: FakeUnitOfWork[Any] = object.__getattribute__(self, "_fake")
        return fake._stand_in(name, missing=AttributeError)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(
            "Stand-ins can't be replaced: pass them to FakeUnitOfWork, "
            f"e.g. FakeUnitOfWork(AppUnitOfWork, {name}=...)."
        )

    def __dir__(self) -> list[str]:
        fake: FakeUnitOfWork[Any] = object.__getattribute__(self, "_fake")
        return sorted(fake._slots)


def _make_slot(factory: Any, is_async: bool) -> RepositorySlot[Any]:
    # Two calls: `is_async` must be a literal for RepositorySlot's overloads
    if is_async:
        return RepositorySlot(factory, is_async=True)
    return RepositorySlot(factory, is_async=False)


class FakeUnitOfWork(Generic[U]):
    """
    Builds a fake of a `UnitOfWork` or `AsyncUnitOfWork` class, with mocked
    repositories and no database.

    `fake.uow` is an object of a generated subclass of the faked class. It
    runs the real `transaction()`, `savepoint()` and `after_commit()` code,
    so hooks, exits, nesting and active-state errors behave as they do with a
    database. Its `__init__` is not called, so attributes set by a custom
    `__init__` are missing, and `use_session()` raises `NotImplementedError`
    in a transaction.

    Each repository slot is replaced by a stand-in, shared by all the
    transactions: a mock built by `mock_repository()` from the class the slot
    declares, unless one is given by slot name. Slots built by a custom
    factory need one.
    """

    uow: U
    """The unit of work to inject, of a subclass of the faked class."""

    def __init__(self, uow_class: type[U], /, **stand_ins: object) -> None:
        """
        :param uow_class: the application's unit of work class
        :param stand_ins: replacements of repositories, by slot name, used
            instead of the automatic mocks
        :raises TypeError: if `uow_class` is not a unit of work class
        :raises ValueError: if a stand-in is given for a name that is not a slot
        """
        if not (
            isinstance(uow_class, type)
            and issubclass(uow_class, UnitOfWork | AsyncUnitOfWork)
        ):
            raise TypeError(
                "FakeUnitOfWork requires a subclass of UnitOfWork or "
                f"AsyncUnitOfWork, got {uow_class!r}."
            )
        is_async = issubclass(uow_class, AsyncUnitOfWork)
        self._uow_class = uow_class
        self._slots = _slots(uow_class)
        for name in stand_ins:
            self._check_name(name)
        self._counts = _Counts()
        self._stand_ins: dict[str, object] = {
            name: mock_repository(slot.repository_class)
            for name, slot in self._slots.items()
            if slot.repository_class is not None
        }
        self._stand_ins.update(stand_ins)
        self._repos = _Repositories(self)

        namespace: dict[str, object] = {
            name: _make_slot(functools.partial(self._stand_in_for, name), is_async)
            for name in self._slots
        }
        namespace["use_session"] = _no_session
        # Not this module: the unit of work refuses slots named like members
        # of classes in the library's modules, and the fake's slots are named
        # like the faked class's ones.
        namespace["__module__"] = uow_class.__module__
        name = f"Fake{uow_class.__name__}"
        namespace["__qualname__"] = name
        metaclass: Any = type(uow_class)
        fake_class = metaclass(name, (uow_class,), namespace)

        # The faked class's `__init__` is skipped, so no bind is needed
        uow = fake_class.__new__(fake_class)
        uow._set_bind(
            SimpleNamespace(
                session_class=functools.partial(
                    _AsyncSession if is_async else _Session, self._counts
                )
            )
        )
        self.uow = uow

    def _stand_in_for(self, name: str, uow: object = None) -> Any:
        """The factory of the fake's slots: every transaction shares the stand-ins."""
        return self._stand_in(name)

    def _check_name(self, name: str, missing: type[Exception] = ValueError) -> None:
        if name not in self._slots:
            slots = ", ".join(sorted(self._slots)) or "none"
            raise missing(
                f"{self._uow_class.__name__} has no repository slot named "
                f"{name!r}. Its slots: {slots}."
            )

    def _stand_in(self, name: str, missing: type[Exception] = ValueError) -> Any:
        """
        :raises missing: if `name` is not a slot
        :raises ValueError: if the slot has a custom factory and was given
            no stand-in
        """
        self._check_name(name, missing)
        try:
            return self._stand_ins[name]
        except KeyError:
            raise ValueError(
                f"{self._uow_class.__name__}.{name} is built by a custom factory, "
                "so its repository class is unknown and it can't be mocked: pass "
                "a stand-in, e.g. FakeUnitOfWork("
                f"{self._uow_class.__name__}, {name}=...)."
            ) from None

    @property
    def repos(self) -> Any:
        """
        The stand-ins, as attributes named like the slots:
        `fake.repos.books.get.return_value = book`. By default each one is
        a mock built by `mock_repository()` from the class the slot declares.

        Typed as `Any`, so that mock attributes type check. Reading a name
        that is not a slot raises `AttributeError`, and reading a slot with
        a custom factory that was given no stand-in raises `ValueError`.
        """
        return self._repos

    @property
    def commits(self) -> int:
        """How many transactions were committed."""
        return self._counts.commits

    @property
    def rollbacks(self) -> int:
        """How many transactions were rolled back, read-only ones included."""
        return self._counts.rollbacks
