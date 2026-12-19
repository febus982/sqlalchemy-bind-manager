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

from collections.abc import Callable
from typing import Any, Generic, Literal, Self, TypeVar, cast, overload

from sqlalchemy_bind_manager._unit_of_work import AsyncUnitOfWork, UnitOfWork
from sqlalchemy_bind_manager._unit_of_work.base import BaseUnitOfWork, SlotBase

R = TypeVar("R")


class RepositorySlot(SlotBase, Generic[R]):
    """
    Declares a repository on a unit of work class. The repository is built
    the first time it is read in a transaction, and the same object is
    returned for the rest of that transaction.

    Use it directly when the repository needs more constructor arguments:

        orders = RepositorySlot(
            lambda uow: OrderRepository(uow, clock), is_async=True
        )

    :param factory: builds the repository from the active unit of work
    :param is_async: True for `AsyncUnitOfWork`, False for `UnitOfWork`
    """

    factory: Callable[[Any], R]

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
        :raises NoActiveTransactionError: outside of a transaction, raised by
            the repository constructor
        """
        if instance is None:
            return self
        if self not in instance._repositories:
            # Stored only once built, so a failure caches nothing
            instance._repositories[self] = self.factory(instance)
        return cast(R, instance._repositories[self])
