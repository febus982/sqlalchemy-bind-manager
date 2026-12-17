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

from collections.abc import Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import (
    Any,
    Generic,
    Literal,
)

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .._unit_of_work.async_ import AsyncUnitOfWork
from ..exceptions import InvalidConfigError, ModelNotFoundError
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
    _uow: AsyncUnitOfWork

    def __init__(
        self,
        uow: AsyncUnitOfWork,
        model_class: type[MODEL] | None = None,
    ) -> None:
        """
        :param uow: the object yielded by `transaction()`
        :param model_class: the mapped class, unless `_model` is set
        :raises InvalidConfigError: if `uow` is not a unit of work of the same
            kind (sync/async)
        :raises InvalidModelError: if the model class is missing or not mapped
        :raises NoActiveTransactionError: if `uow` has no active transaction
        """
        if not isinstance(uow, AsyncUnitOfWork):
            raise InvalidConfigError(UOW_REQUIRED_MESSAGE)
        super().__init__(model_class=model_class)
        # Fails here instead of at the first query. The session is not kept, so
        # the repository can't be used after the block.
        _ = uow.session
        self._uow = uow

    @property
    def _session(self) -> AsyncSession:
        """
        :return: the session of the active transaction
        :raises NoActiveTransactionError: outside of a transaction
        """
        return self._uow.session

    def _operation(self) -> AbstractAsyncContextManager[None]:
        """
        Guards the use of the session: every method does it inside this
        context manager. Never `yield` inside it.

        :raises NoActiveTransactionError: outside of a transaction
        :raises ConcurrentSessionError: if another task or thread is running
            an operation of this transaction
        """
        return self._uow._operation()

    async def get(self, identifier: PRIMARY_KEY) -> MODEL:
        """Get a model by primary key.

        :param identifier: The primary key
        :return: A model instance
        :raises ModelNotFoundError: No model has been found using the primary key
        """
        async with self._operation():
            model = await self._session.get(self._model, identifier)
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

        async with self._operation():
            return [x for x in (await self._session.execute(stmt)).scalars()]

    async def save(self, instance: MODEL) -> MODEL:
        """Persist a model, flushing it to the database.

        :param instance: A mapped object instance to be persisted
        :return: The model instance after being persisted
        """
        self._fail_if_invalid_models([instance])
        async with self._operation():
            self._session.add(instance)
            await self._session.flush()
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
        async with self._operation():
            self._session.add_all(instances)
            await self._session.flush()
        return instances

    async def delete(self, instance: MODEL) -> None:
        """Deletes a model, flushing the deletion to the database.

        :param instance: The model instance
        """
        self._fail_if_invalid_models([instance])
        async with self._operation():
            await self._session.delete(instance)
            await self._session.flush()

    async def delete_many(self, instances: Iterable[MODEL]) -> None:
        """Deletes many models, flushing the deletions to the database.

        :param instances: The model instances
        """
        instances = list(instances)  # Validation would consume a generator
        self._fail_if_invalid_models(instances)
        async with self._operation():
            for instance in instances:
                await self._session.delete(instance)
            await self._session.flush()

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

        async with self._operation():
            result = await self._session.execute(stmt)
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

        async with self._operation():
            total_items_count = (await self._session.execute(count_stmt)).scalar() or 0
            result_items = [
                x for x in (await self._session.execute(paginated_stmt)).scalars()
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

        async with self._operation():
            total_items_count = (await self._session.execute(count_stmt)).scalar() or 0
            result_items = [
                x for x in (await self._session.execute(paginated_stmt)).scalars()
            ]

        return CursorPaginatedResultPresenter.build_result(
            result_items=result_items,
            total_items_count=total_items_count,
            items_per_page=self._sanitised_query_limit(items_per_page),
            cursor_reference=cursor_reference,
            is_before_cursor=is_before_cursor,
        )
