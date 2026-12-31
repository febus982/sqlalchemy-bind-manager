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

from collections.abc import Callable
from typing import Any, Generic, Literal, Self, TypeVar, cast, overload

from sqlalchemy_bind_manager._repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager._repository.base_repository import (
    BaseRepository,
    is_mapped_class,
)
from sqlalchemy_bind_manager._unit_of_work import AsyncUnitOfWork, UnitOfWork
from sqlalchemy_bind_manager._unit_of_work.base import BaseUnitOfWork, SlotBase
from sqlalchemy_bind_manager._unit_of_work.guard import NO_TRANSACTION_MESSAGE
from sqlalchemy_bind_manager.exceptions import (
    InvalidModelError,
    NoActiveTransactionError,
)

R = TypeVar("R")
M = TypeVar("M")
RS = TypeVar("RS", bound=SQLAlchemyRepository[Any])
RA = TypeVar("RA", bound=SQLAlchemyAsyncRepository[Any])


class RepositorySlot(SlotBase, Generic[R]):
    """
    Declares a repository on a unit of work class. The repository is built
    the first time it is read in a transaction, and the same object is
    returned for the rest of that transaction.

    Use it directly when the repository needs more constructor arguments:

        def build_orders(uow: AsyncUnitOfWork) -> OrderRepository:
            return OrderRepository(uow=uow, clock=clock)

        class AppUnitOfWork(AsyncUnitOfWork):
            orders = RepositorySlot(build_orders, is_async=True)

    A lambda works too. With mypy older than 2.0, an async lambda also needs
    the attribute to be annotated, otherwise mypy reports a false `arg-type`
    error:

        class AppUnitOfWork(AsyncUnitOfWork):
            orders: RepositorySlot[OrderRepository] = RepositorySlot(
                lambda uow: OrderRepository(uow=uow, clock=clock), is_async=True
            )

    :param factory: builds the repository from the active unit of work
    :param is_async: True for `AsyncUnitOfWork`, False for `UnitOfWork`
    """

    factory: Callable[[Any], R]
    # The class the factory builds, set by repository() and async_repository().
    # None for other factories. The testing module mocks it.
    repository_class: type | None = None

    @overload
    def __init__(
        self,
        factory: Callable[[AsyncUnitOfWork], R],
        *,
        is_async: Literal[True],
    ) -> None: ...

    @overload
    def __init__(
        self,
        factory: Callable[[UnitOfWork], R],
        *,
        is_async: Literal[False],
    ) -> None: ...

    def __init__(self, factory: Callable[[Any], R], *, is_async: bool) -> None:
        self.factory = factory
        self.is_async = is_async

    @overload
    def __get__(self, instance: None, owner: type) -> Self: ...

    @overload
    def __get__(self, instance: BaseUnitOfWork[Any, Any, Any], owner: type) -> R: ...

    def __get__(
        self, instance: BaseUnitOfWork[Any, Any, Any] | None, owner: type
    ) -> Self | R:
        """
        :return: the slot itself when read on the class, otherwise the
            repository of the active transaction
        :raises NoActiveTransactionError: outside of a transaction, also
            after the block that built the repository
        """
        if instance is None:
            return self
        if instance._active_session is None:
            raise NoActiveTransactionError(NO_TRANSACTION_MESSAGE)
        if self not in instance._repositories:
            # Stored only once built, so a failure caches nothing
            instance._repositories[self] = self.factory(instance)
        return cast(R, instance._repositories[self])


def _factory(
    target: object,
    generic: type[SQLAlchemyRepository[Any]] | type[SQLAlchemyAsyncRepository[Any]],
) -> tuple[Callable[[Any], Any], type]:
    """
    :param target: a mapped model, or a repository class that sets `_model`
    :param generic: the repository class to build for a model, which a
        repository class must also extend
    :return: a function building the repository from the active unit of work,
        and the class of the repository it builds
    :raises InvalidModelError: if the model is missing or not mapped
    :raises TypeError: if the repository class is of the wrong kind (sync/async)
    """
    if isinstance(target, type) and issubclass(target, BaseRepository):
        if not issubclass(target, generic):
            expected = (
                "repository()"
                if generic is SQLAlchemyAsyncRepository
                else "async_repository()"
            )
            raise TypeError(
                f"{target.__name__} is a repository of the wrong kind: "
                f"use {expected} for it."
            )
        if not is_mapped_class(getattr(target, "_model", None)):
            raise InvalidModelError(
                f"{target.__name__} must set `_model` to a mapped class "
                "to be used in a slot, or pass the model instead."
            )
        repository_class: type = target
        factory: Callable[[Any], Any] = lambda uow: target(uow=uow)  # noqa: E731
    elif is_mapped_class(target):
        repository_class = generic
        factory = lambda uow: generic(uow=uow, model_class=target)  # noqa: E731
    else:
        raise InvalidModelError(
            f"{target!r} is neither a mapped model nor a repository class "
            "that sets `_model`."
        )
    return factory, repository_class


# A repository class matches both overloads: the first, more specific one, wins
@overload
def repository(target: type[RS]) -> RepositorySlot[RS]: ...  # type: ignore[overload-overlap]


@overload
def repository(target: type[M]) -> RepositorySlot[SQLAlchemyRepository[M]]: ...


def repository(target: type[Any]) -> RepositorySlot[Any]:
    """
    Declares a repository on a `UnitOfWork` class.

    :param target: a mapped model, to use `SQLAlchemyRepository`, or a
        repository class that sets `_model`
    :raises InvalidModelError: if the model is missing or not mapped
    :raises TypeError: if the repository class is of the other kind (sync/async)
    """
    factory, repository_class = _factory(target, SQLAlchemyRepository)
    slot: RepositorySlot[Any] = RepositorySlot(factory, is_async=False)
    slot.repository_class = repository_class
    return slot


@overload
def async_repository(target: type[RA]) -> RepositorySlot[RA]: ...  # type: ignore[overload-overlap]


@overload
def async_repository(
    target: type[M],
) -> RepositorySlot[SQLAlchemyAsyncRepository[M]]: ...


def async_repository(target: type[Any]) -> RepositorySlot[Any]:
    """
    Declares a repository on an `AsyncUnitOfWork` class.

    :param target: a mapped model, to use `SQLAlchemyAsyncRepository`, or a
        repository class that sets `_model`
    :raises InvalidModelError: if the model is missing or not mapped
    :raises TypeError: if the repository class is of the other kind (sync/async)
    """
    factory, repository_class = _factory(target, SQLAlchemyAsyncRepository)
    slot: RepositorySlot[Any] = RepositorySlot(factory, is_async=True)
    slot.repository_class = repository_class
    return slot
