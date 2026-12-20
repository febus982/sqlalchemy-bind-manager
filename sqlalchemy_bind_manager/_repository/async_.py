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
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from typing import (
    Any,
    Generic,
    Literal,
    Self,
    cast,
)

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .._bind_manager import SQLAlchemyAsyncBind
from .._unit_of_work.async_ import AsyncUnitOfWork
from .._unit_of_work.guard import NO_TRANSACTION_MESSAGE
from ..exceptions import (
    InvalidConfigError,
    ModelNotFoundError,
    NoActiveTransactionError,
)
from .base_repository import (
    UOW_REQUIRED_MESSAGE,
    BaseRepository,
)
from .common import (
    MODEL,
    PRIMARY_KEY,
    CursorPaginatedResult,
    CursorReference,
    PaginatedResult,
)
from .result_presenters import CursorPaginatedResultPresenter, PaginatedResultPresenter


class SQLAlchemyAsyncRepository(
    Generic[MODEL],
    BaseRepository[MODEL],
):
    # Exactly one is set: the caller's active unit of work, built with `uow=`, or a
    # unit of work of the repository's own, built with `bind=`
    _uow: AsyncUnitOfWork | None
    _own_uow: AsyncUnitOfWork | None

    def __init__(
        self,
        *,
        uow: AsyncUnitOfWork | None = None,
        model_class: type[MODEL] | None = None,
        bind: SQLAlchemyAsyncBind | None = None,
    ) -> None:
        """
        Pass either `uow` or `bind`, by keyword.

        :param uow: the object yielded by `transaction()`: the methods run in
            that transaction
        :param model_class: the mapped class, unless `_model` is set
        :param bind: a bind from `get_async_bind()`: each method runs in its
            own transaction, committed before it returns
        :raises InvalidConfigError: if both or neither of `uow` and `bind` are
            given, or if `uow` is not a unit of work of the same kind
            (sync/async)
        :raises UnsupportedBindError: if `bind` is a sync bind
        :raises InvalidModelError: if the model class is missing or not mapped
        :raises NoActiveTransactionError: if `uow` has no active transaction
        """
        if isinstance(uow, AsyncUnitOfWork) and bind is None:
            super().__init__(model_class=model_class)
            # Fails here instead of at the first query. The repository can't
            # be used after the block either: `use_session()` refuses it.
            if not uow.is_active:
                raise NoActiveTransactionError(NO_TRANSACTION_MESSAGE)
            self._uow, self._own_uow = uow, None
        elif uow is None and bind is not None:
            super().__init__(model_class=model_class)
            self._uow, self._own_uow = None, AsyncUnitOfWork([bind])
        else:
            raise InvalidConfigError(UOW_REQUIRED_MESSAGE)

    @asynccontextmanager
    async def _session(self, *, read_only: bool = False) -> AsyncIterator[AsyncSession]:
        """
        Guards the use of the session: every method uses the session inside
        this context manager. Never `yield` inside it.

        A repository built with a bind runs each block in its own
        transaction, committed when the block ends without errors.

        :param read_only: for a repository built with a bind, roll back
            instead of committing, and refuse writes. Ignored for a
            repository built with a unit of work: its transaction decides.
        :return: a context manager that yields the session of the transaction
        :raises NoActiveTransactionError: outside of a transaction
        :raises ConcurrentSessionError: if another task or thread is running
            an operation of this transaction
        :raises TransactionAlreadyActiveError: for a repository built with a
            bind, if a block of the same repository is already open in this
            task: use `_transaction()` to run several operations
        """
        if self._own_uow is None:
            # Built with `uow=`: the constructor sets exactly one of the two
            async with cast(AsyncUnitOfWork, self._uow).use_session() as session:
                yield session
        else:
            async with (
                self._own_uow.transaction(read_only=read_only) as active_uow,
                active_uow.use_session() as session,
            ):
                yield session

    @asynccontextmanager
    async def _transaction(self, *, read_only: bool = False) -> AsyncIterator[Self]:
        """
        Runs several operations in one transaction: use the repository it
        yields, not `self`, inside the block.

        For a repository built with a unit of work, yields `self`: the
        operations already share the caller's transaction. For a repository
        built with a bind, opens a transaction of a new unit of work, and
        yields a copy of the repository bound to it, committed when the
        block ends without errors.

        The block can contain `yield`, as long as `_session()` blocks don't:
        the transaction stays open, but not in use, while the generator is
        paused. With a bind it holds a connection until the generator ends
        or is closed.

        :param read_only: for a repository built with a bind, roll back
            instead of committing, and refuse writes. Ignored for a
            repository built with a unit of work: its transaction decides.
        :return: a context manager that yields a repository bound to the
            transaction
        """
        if self._own_uow is None:
            yield self
            return
        # A new unit of work, not `self._own_uow`: a generator paused inside the
        # block leaves its transaction marked as active in the caller's
        # context, where it would refuse the repository's other calls.
        async with AsyncUnitOfWork([self._own_uow._bind]).transaction(
            read_only=read_only
        ) as active_uow:
            bound = copy.copy(self)
            bound._uow, bound._own_uow = active_uow, None
            yield bound

    async def get(self, identifier: PRIMARY_KEY) -> MODEL:
        """Get a model by primary key.

        :param identifier: The primary key
        :return: A model instance
        :raises ModelNotFoundError: No model has been found using the primary key
        """
        async with self._session(read_only=True) as session:
            model = await session.get(self._model, identifier)
        if model is None:
            raise ModelNotFoundError("No rows found for provided primary key.")
        return model

    async def get_many(self, identifiers: Iterable[PRIMARY_KEY]) -> list[MODEL]:
        """Get a list of models by primary keys.

        :param identifiers: A list of primary keys
        :return: A list of models
        """
        stmt = select(self._model).where(
            getattr(self._model, self._model_pk()).in_(identifiers)
        )

        async with self._session(read_only=True) as session:
            return [x for x in (await session.execute(stmt)).scalars()]

    async def save(self, instance: MODEL) -> MODEL:
        """Persist a model, flushing it to the database.

        :param instance: A mapped object instance to be persisted
        :return: The model instance after being persisted
        """
        self._fail_if_invalid_models([instance])
        async with self._session() as session:
            session.add(instance)
            await session.flush()
        return instance

    async def save_many(
        self,
        instances: Iterable[MODEL],
    ) -> Iterable[MODEL]:
        """Persist many models, flushing them to the database.

        :param instances: The mapped objects to be persisted
        :return: The model instances after being persisted
        """
        instances = list(instances)  # Validation would consume a generator
        self._fail_if_invalid_models(instances)
        async with self._session() as session:
            session.add_all(instances)
            await session.flush()
        return instances

    async def delete(self, instance: MODEL) -> None:
        """Deletes a model, flushing the deletion to the database.

        :param instance: The model instance
        """
        self._fail_if_invalid_models([instance])
        async with self._session() as session:
            await session.delete(instance)
            await session.flush()

    async def delete_many(self, instances: Iterable[MODEL]) -> None:
        """Deletes many models, flushing the deletions to the database.

        :param instances: The model instances
        """
        instances = list(instances)  # Validation would consume a generator
        self._fail_if_invalid_models(instances)
        async with self._session() as session:
            for instance in instances:
                await session.delete(instance)
            await session.flush()

    async def find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
    ) -> list[MODEL]:
        """Find models using filters.

        E.g.

            # find all models with name = John
            find(search_params={"name":"John"})

            # find all models ordered by `name` column
            find(order_by=["name"])

            # find all models with reversed order by `name` column
            find(order_by=[("name", "desc")])

        :param search_params: A mapping containing equality filters
        :param order_by:
        :return: A collection of models
        """
        stmt = self._find_query(search_params, order_by)

        async with self._session(read_only=True) as session:
            result = await session.execute(stmt)
            return [x for x in result.scalars()]

    async def paginated_find(
        self,
        items_per_page: int,
        page: int = 1,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
    ) -> PaginatedResult[MODEL]:
        """Find models using filters and limit/offset pagination. Returned results
        do include pagination metadata.

        E.g.

            # find all models with name = John
            paginated_find(search_params={"name":"John"})

            # find first 50 models with name = John
            paginated_find(50, search_params={"name":"John"})

            # find 50 models with name = John, skipping 2 pages (100)
            paginated_find(50, 3, search_params={"name":"John"})

            # find all models ordered by `name` column
            paginated_find(order_by=["name"])

            # find all models with reversed order by `name` column
            paginated_find(order_by=[("name", "desc")])

        :param items_per_page: Number of models to retrieve
        :param page: Page to retrieve
        :param search_params: A mapping containing equality filters
        :param order_by:
        :return: A collection of models
        """
        find_stmt = self._find_query(search_params, order_by)
        count_stmt = self._count_query(find_stmt)
        paginated_stmt = self._paginate_query_by_page(find_stmt, page, items_per_page)

        async with self._session(read_only=True) as session:
            total_items_count = (await session.execute(count_stmt)).scalar() or 0
            result_items = [
                x for x in (await session.execute(paginated_stmt)).scalars()
            ]

        return PaginatedResultPresenter.build_result(
            result_items=result_items,
            total_items_count=total_items_count,
            page=page,
            items_per_page=self._sanitised_query_limit(items_per_page),
        )

    async def cursor_paginated_find(
        self,
        items_per_page: int,
        cursor_reference: CursorReference | None = None,
        is_before_cursor: bool = False,
        search_params: Mapping[str, Any] | None = None,
    ) -> CursorPaginatedResult[MODEL]:
        """Find models using filters and cursor based pagination. Returned results
        do include pagination metadata.

        E.g.

            # finds all models with name = John
            cursor_paginated_find(search_params={"name":"John"})

            # finds first 50 models with name = John
            cursor_paginated_find(50, search_params={"name":"John"})

            # finds first 50 models after the one with "id" 123
            cursor_paginated_find(50, CursorReference(column="id", value=123))

            # finds last 50 models before the one with "id" 123
            cursor_paginated_find(50, CursorReference(column="id", value=123), True)

        :param items_per_page: Number of models to retrieve
        :param cursor_reference: A cursor reference containing ordering column
            and threshold value
        :param is_before_cursor: If True it will return items before the cursor,
            otherwise items after
        :param search_params: A mapping containing equality filters
        :return: A collection of models
        """
        find_stmt = self._find_query(search_params)
        count_stmt = self._count_query(find_stmt)
        paginated_stmt = self._cursor_paginated_query(
            find_stmt,
            cursor_reference=cursor_reference,
            is_before_cursor=is_before_cursor,
            items_per_page=items_per_page,
        )

        async with self._session(read_only=True) as session:
            total_items_count = (await session.execute(count_stmt)).scalar() or 0
            result_items = [
                x for x in (await session.execute(paginated_stmt)).scalars()
            ]

        return CursorPaginatedResultPresenter.build_result(
            result_items=result_items,
            total_items_count=total_items_count,
            items_per_page=self._sanitised_query_limit(items_per_page),
            cursor_reference=cursor_reference,
            is_before_cursor=is_before_cursor,
        )
