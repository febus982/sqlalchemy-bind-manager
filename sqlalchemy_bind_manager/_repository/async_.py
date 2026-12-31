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
import functools
import inspect
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Mapping
from contextlib import aclosing, asynccontextmanager
from typing import (
    Any,
    Generic,
    Literal,
    Self,
)

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncResult, AsyncScalarResult, AsyncSession

from .._bind_manager import SQLAlchemyAsyncBind
from .._unit_of_work.async_ import AsyncUnitOfWork
from ..exceptions import (
    InvalidConfigError,
    ModelNotFoundError,
)
from .base_repository import (
    UOW_REQUIRED_MESSAGE,
    BaseRepository,
)
from .common import (
    MODEL,
    ORDER_BY,
    PRIMARY_KEY,
    CursorPaginatedResult,
    PaginatedResult,
)
from .loading import loader_options
from .result_presenters import PaginatedResultPresenter


class SQLAlchemyAsyncRepository(
    Generic[MODEL],
    BaseRepository[MODEL],
):
    # The caller's active unit of work, built with `uow=`, or a unit of work of the
    # repository's own, built with `bind=`, which then also sets `_bind`
    _uow: AsyncUnitOfWork
    _bind: SQLAlchemyAsyncBind | None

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
        """
        if (uow is None) == (bind is None):
            raise InvalidConfigError(UOW_REQUIRED_MESSAGE)

        super().__init__(model_class=model_class)
        self._bind = bind
        if bind is not None:
            # The unit of work checks the bind
            self._uow = AsyncUnitOfWork([bind])
        elif isinstance(uow, AsyncUnitOfWork):
            self._uow = uow
        else:
            raise InvalidConfigError(UOW_REQUIRED_MESSAGE)

    @staticmethod
    def _wrap_method_in_transaction(
        method: Callable[..., Any],
    ) -> Callable[..., Any]:
        """
        :param method: a public method of the class
        :return: the wrapper running it in a transaction of its own on a
            repository built with a bind
        :raises TypeError: if the method is neither a coroutine function
            nor an async generator function
        """
        if inspect.isasyncgenfunction(method):

            @functools.wraps(method)
            async def generator(self: Self, *args: Any, **kwargs: Any) -> Any:
                if self._bind is None:
                    async with aclosing(method(self, *args, **kwargs)) as results:
                        async for result in results:
                            yield result
                    return
                # A new unit of work, not `self._uow`: the generator runs in
                # its caller's context, so while it is paused its transaction
                # would be marked as active there, and refuse the caller's
                # other calls
                async with (
                    self._bound_to(AsyncUnitOfWork([self._bind])) as repo,
                    aclosing(method(repo, *args, **kwargs)) as results,
                ):
                    async for result in results:
                        yield result

            return generator
        if not inspect.iscoroutinefunction(method):
            raise TypeError(
                f"{method.__qualname__} is not async, and every public method "
                "of an async repository must be: `async def`, so that it runs "
                "in the repository's transaction. Make it async, or make it "
                "protected, with a name starting with `_`."
            )

        @functools.wraps(method)
        async def coroutine(self: Self, *args: Any, **kwargs: Any) -> Any:
            if self._bind is None:
                return await method(self, *args, **kwargs)
            # The repository's own unit of work, unlike generators: a call
            # inside one of its `_use_session()` blocks is refused, not run in a
            # transaction of its own
            async with self._bound_to(self._uow) as repo:
                return await method(repo, *args, **kwargs)

        return coroutine

    @asynccontextmanager
    async def _use_session(self) -> AsyncIterator[AsyncSession]:
        """
        Lends the session of the transaction for one operation: the
        transaction is marked as in use, and released when the block ends.
        Every block in a method shares the same session and transaction.

        Every method uses the session inside this context manager. Never
        `yield` inside it.

        Public methods always run it on a repository bound to a transaction.
        Run directly on a repository built with a bind, each block is a
        transaction of its own, committed when the block ends without errors.

        :return: a context manager that yields the session of the transaction
        :raises NoActiveTransactionError: outside of a transaction
        :raises ConcurrentSessionError: if another task is running an
            operation of this transaction
        :raises TransactionAlreadyActiveError: run directly on a repository
            built with a bind, if a block of the same repository is already
            open in this task
        """
        if self._bind is None:
            async with self._uow.use_session() as session:
                yield session
        else:
            async with (
                self._uow.transaction() as active_uow,
                active_uow.use_session() as session,
            ):
                yield session

    @asynccontextmanager
    async def _bound_to(self, uow: AsyncUnitOfWork) -> AsyncIterator[Self]:
        """
        :param uow: the unit of work to open the transaction of
        :return: a context manager that yields a copy of the repository
            bound to the transaction, committed when the block ends without
            errors
        """
        async with uow.transaction() as active_uow:
            bound = copy.copy(self)
            bound._uow, bound._bind = active_uow, None
            yield bound

    async def _start_stream(
        self, session: AsyncSession, stmt: Select, batch_size: int
    ) -> AsyncScalarResult[Any]:
        """
        Runs a query whose results are loaded in batches, with a server-side
        cursor where the driver supports it.

        :param session: the session to run the query in
        :param stmt: a select of a single model or column
        :param batch_size: Number of results in each batch
        :return: The result, to read with `fetchmany(batch_size)`
        """
        if self._drops_unread_rows(session.sync_session):
            # `stream_scalars()` always asks for a server-side cursor
            result = await session.execute(stmt)
            return AsyncResult(result).scalars().yield_per(batch_size)
        return await session.stream_scalars(
            stmt, execution_options={"yield_per": batch_size}
        )

    async def _stream(
        self, stmt: Select, batch_size: int = 100
    ) -> AsyncGenerator[list[Any], None]:
        """
        Runs a query and yields its results in lists, holding the session only
        while it fetches each one, so that other operations can run in between.

        Call it from a public generator method: on a repository built with a
        bind, that method's transaction is what keeps the result open.

        :param stmt: a select of a single model or column
        :param batch_size: Number of results in each list. The last one can be
            shorter
        :return: A generator of lists of results, never empty ones
        :raises ValueError: when the iteration starts, if `batch_size` is lower
            than 1
        """
        self._check_batch_size(batch_size)
        async with self._use_session() as session:
            result = await self._start_stream(session, stmt, batch_size)
        while True:
            async with self._use_session():
                batch = await result.fetchmany(batch_size)
            if not batch:
                return
            yield list(batch)

    async def get(
        self, identifier: PRIMARY_KEY, *, load: Iterable[str] | None = None
    ) -> MODEL:
        """Get a model by primary key.

        :param identifier: The primary key
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :return: A model instance
        :raises ModelNotFoundError: No model has been found using the primary key
        :raises UnmappedPropertyError: if a name in `load` is not a relationship
        :raises InvalidConfigError: if a relationship in `load` is mapped as
            `lazy="dynamic"` or `lazy="write_only"`, or its `info` has an
            invalid `"bind_manager.load_strategy"`
        """
        stmt = self._get_query(identifier).options(*loader_options(self._model, load))
        async with self._use_session() as session:
            # Not `session.get()`: like the other methods, this flushes the changes
            # first and applies the options, also if the model is already loaded
            model = (await session.execute(stmt)).scalars().unique().one_or_none()
        if model is None:
            raise ModelNotFoundError("No rows found for provided primary key.")
        return model

    async def get_many(
        self, identifiers: Iterable[PRIMARY_KEY], *, load: Iterable[str] | None = None
    ) -> list[MODEL]:
        """Get a list of models by primary keys.

        :param identifiers: The primary keys, each in any form `get()` accepts
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :return: A list of models
        :raises InvalidRequestError: if an identifier doesn't match the primary key
        :raises UnmappedPropertyError: if a name in `load` is not a relationship
        :raises InvalidConfigError: if a relationship in `load` is mapped as
            `lazy="dynamic"` or `lazy="write_only"`, or its `info` has an
            invalid `"bind_manager.load_strategy"`
        """
        stmt = self._get_many_query(identifiers).options(
            *loader_options(self._model, load)
        )

        async with self._use_session() as session:
            return list((await session.execute(stmt)).scalars().unique())

    async def save(self, instance: MODEL) -> MODEL:
        """Persist a model, flushing it to the database.

        :param instance: A mapped object instance to be persisted
        :return: The model instance after being persisted
        """
        self._fail_if_invalid_models([instance])
        async with self._use_session() as session:
            session.add(instance)
            await session.flush()
        return instance

    async def save_many(
        self,
        instances: Iterable[MODEL],
    ) -> list[MODEL]:
        """Persist many models, flushing them to the database.

        :param instances: The mapped objects to be persisted
        :return: The model instances after being persisted
        """
        instances = list(instances)  # Validation would consume a generator
        self._fail_if_invalid_models(instances)
        async with self._use_session() as session:
            session.add_all(instances)
            await session.flush()
        return instances

    async def delete(self, instance: MODEL) -> None:
        """Deletes a model, flushing the deletion to the database.

        :param instance: The model instance
        """
        self._fail_if_invalid_models([instance])
        async with self._use_session() as session:
            await session.delete(instance)
            await session.flush()

    async def delete_many(self, instances: Iterable[MODEL]) -> None:
        """Deletes many models, flushing the deletions to the database.

        :param instances: The model instances
        """
        instances = list(instances)  # Validation would consume a generator
        self._fail_if_invalid_models(instances)
        async with self._use_session() as session:
            for instance in instances:
                await session.delete(instance)
            await session.flush()

    async def find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
        *,
        load: Iterable[str] | None = None,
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
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :return: A collection of models
        :raises UnmappedPropertyError: if a name in `load` is not a relationship
        :raises InvalidConfigError: if a relationship in `load` is mapped as
            `lazy="dynamic"` or `lazy="write_only"`, or its `info` has an
            invalid `"bind_manager.load_strategy"`
        """
        stmt = self._find_query(search_params, order_by).options(
            *loader_options(self._model, load)
        )

        async with self._use_session() as session:
            result = await session.execute(stmt)
            return list(result.scalars().unique())

    async def stream_find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
        batch_size: int = 100,
        *,
        load: Iterable[str] | None = None,
    ) -> AsyncGenerator[list[MODEL], None]:
        """Find models using filters, like `find()`, and yield them in lists, without
        loading them all at once. The lists come from a single query.

        E.g.

            async for models in stream_find({"name": "John"}, batch_size=500):
                ...

        With a unit of work, iterate inside the transaction. With a bind, the
        stream holds a transaction and a connection until it ends: to leave the
        loop early, use `contextlib.aclosing()`, which releases them at once.
        Until then its models belong to that transaction, which stores their
        changes, and `save()` and `delete()` refuse them: to change streamed
        models, use a unit of work.

        Models with a collection mapped as `lazy="joined"` can't be streamed,
        because a batch could end in the middle of one: map it as
        `lazy="selectin"`, or leave the default and name it in `load`.

        :param search_params: A mapping containing equality filters
        :param order_by:
        :param batch_size: Number of models in each list. The last one can be
            shorter
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :return: A generator of lists of models, never empty ones
        :raises ValueError: when the iteration starts, if `batch_size` is lower
            than 1
        :raises UnmappedPropertyError: when the iteration starts, if a name in
            `load` is not a relationship
        :raises InvalidConfigError: when the iteration starts, if a
            relationship in `load` is mapped as `lazy="dynamic"` or
            `lazy="write_only"`, or its `info` has an invalid
            `"bind_manager.load_strategy"`
        """
        stmt = self._find_query(search_params, order_by).options(
            *loader_options(self._model, load)
        )
        async for models in self._stream(stmt, batch_size):
            yield models

    async def paginated_find(
        self,
        items_per_page: int,
        page: int = 1,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
        *,
        load: Iterable[str] | None = None,
    ) -> PaginatedResult[MODEL]:
        """Find models using filters and limit/offset pagination. Returned results
        do include pagination metadata.

        E.g.

            # find first 50 models with name = John
            paginated_find(50, search_params={"name":"John"})

            # find 50 models with name = John, skipping 2 pages (100)
            paginated_find(50, 3, search_params={"name":"John"})

            # find the first 10 models ordered by `name` column
            paginated_find(10, order_by=["name"])

            # find the first 10 models in reverse order of the `name` column
            paginated_find(10, order_by=[("name", "desc")])

        :param items_per_page: Number of models to retrieve
        :param page: Page to retrieve
        :param search_params: A mapping containing equality filters
        :param order_by:
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :return: A collection of models
        :raises UnmappedPropertyError: if a name in `load` is not a relationship
        :raises InvalidConfigError: if a relationship in `load` is mapped as
            `lazy="dynamic"` or `lazy="write_only"`, or its `info` has an
            invalid `"bind_manager.load_strategy"`
        """
        options = loader_options(self._model, load)
        find_stmt = self._find_query(search_params, order_by)
        count_stmt = self._count_query(find_stmt)
        paginated_stmt = self._paginate_query_by_page(find_stmt, page, items_per_page)

        async with self._use_session() as session:
            total_items_count = (await session.execute(count_stmt)).scalar() or 0
            result_items = list(
                (await session.execute(paginated_stmt.options(*options)))
                .scalars()
                .unique()
            )

        return PaginatedResultPresenter.build_result(
            result_items=result_items,
            total_items_count=total_items_count,
            page=page,
            items_per_page=self._sanitised_query_limit(items_per_page),
        )

    async def cursor_paginated_find(
        self,
        items_per_page: int,
        cursor: str | None = None,
        find_before_cursor: bool = False,
        search_params: Mapping[str, Any] | None = None,
        order_by: ORDER_BY | None = None,
        *,
        load: Iterable[str] | None = None,
        count_total: bool = False,
    ) -> CursorPaginatedResult[MODEL]:
        """Find models using filters and cursor based pagination. Returned results
        do include pagination metadata.

        Cursors are strings that mark the position of a row. Take them from the
        `page_info` of a page, and pass them with the same `search_params` and
        `order_by`. The other parameters can change between pages.

        E.g.

            # finds first 50 models with name = John
            page = cursor_paginated_find(50, search_params={"name":"John"})

            # finds the 50 models after them
            cursor_paginated_find(
                50, page.page_info.end_cursor, search_params={"name":"John"}
            )

            # finds last 50 models before a cursor, by creation date
            cursor_paginated_find(50, cursor, True, order_by=["created_at"])

        :param items_per_page: Number of models to retrieve
        :param cursor: The cursor of a row, or None for the first page
        :param find_before_cursor: If True it will return items before the cursor,
            otherwise items after. It has no effect without a cursor
        :param search_params: A mapping containing equality filters
        :param order_by: A list of columns, or tuples (column, direction). The
            primary key is always added, so values can repeat. Prefer columns that
            can't be NULL: the position of the others depends on the database, and
            some of their pages are slower
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :param count_total: If True, `total_items` is the number of models in all the
            pages, otherwise None. Counting them is another query, slower than
            the page itself in a large table
        :return: A collection of models
        :raises InvalidCursorError: if the cursor is malformed, or was made with
            another model, `search_params` or `order_by`
        :raises UnmappedPropertyError: if a name in `load` is not a relationship,
            or one in `search_params` or `order_by` is not a column
        :raises InvalidConfigError: if a relationship in `load` is mapped as
            `lazy="dynamic"` or `lazy="write_only"`, or its `info` has an
            invalid `"bind_manager.load_strategy"`. Also if the codec of the
            repository doesn't support the type of an ordering column, or if it is
            a `SET` of MySQL or MariaDB
        """
        options = loader_options(self._model, load)
        # Read twice, and it can be a generator
        order_by = tuple(order_by or ())
        find_stmt = self._find_query(search_params)
        paginated_stmt = self._cursor_paginated_query(
            find_stmt,
            cursor=cursor,
            find_before_cursor=find_before_cursor,
            items_per_page=items_per_page,
            order_by=order_by,
            search_params=search_params,
        )

        async with self._use_session() as session:
            total_items_count = None
            if count_total:
                count_stmt = self._count_query(find_stmt)
                total_items_count = (await session.execute(count_stmt)).scalar() or 0
            result = await session.execute(paginated_stmt.options(*options))
            # By model: the other columns can have values that can't be hashed
            rows = result.unique(lambda row: id(row[0])).all()

        return self._build_cursor_page(
            rows,
            total_items_count,
            cursor=cursor,
            find_before_cursor=find_before_cursor,
            items_per_page=items_per_page,
            order_by=order_by,
            search_params=search_params,
        )
