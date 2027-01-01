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

from collections.abc import AsyncGenerator, Generator, Iterable, Mapping
from typing import (
    Any,
    Literal,
    Protocol,
)

from .common import (
    MODEL,
    ORDER_BY,
    PRIMARY_KEY,
    CursorPaginatedResult,
    PaginatedResult,
)


class SQLAlchemyAsyncRepositoryInterface(Protocol[MODEL]):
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
        ...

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
        ...

    async def save(self, instance: MODEL) -> MODEL:
        """Persist a model, flushing it to the database.

        :param instance: A mapped object instance to be persisted
        :return: The model instance after being persisted
        """
        ...

    async def save_many(self, instances: Iterable[MODEL]) -> list[MODEL]:
        """Persist many models, flushing them to the database.

        :param instances: The mapped objects to be persisted
        :return: The model instances after being persisted
        """
        ...

    async def delete(self, instance: MODEL) -> None:
        """Deletes a model, flushing the deletion to the database.

        :param instance: The model instance
        """
        ...

    async def delete_many(self, instances: Iterable[MODEL]) -> None:
        """Deletes many models, flushing the deletions to the database.

        :param instances: The model instances
        """
        ...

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
        ...

    # Not `async def`: calling an async generator returns the iterator
    def stream_find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
        *,
        batch_size: int = 100,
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
        ...

    async def paginated_find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
        items_per_page: int = 50,
        page: int = 1,
        *,
        load: Iterable[str] | None = None,
    ) -> PaginatedResult[MODEL]:
        """Find models using filters and limit/offset pagination. Returned results
        do include pagination metadata.

        E.g.

            # find first 50 models with name = John
            paginated_find({"name":"John"})

            # find 50 models with name = John, skipping 2 pages (100)
            paginated_find({"name":"John"}, page=3)

            # find the first 10 models ordered by `name` column
            paginated_find(order_by=["name"], items_per_page=10)

            # find the first 10 models in reverse order of the `name` column
            paginated_find(order_by=[("name", "desc")], items_per_page=10)

        :param search_params: A mapping containing equality filters
        :param order_by:
        :param items_per_page: Number of models to retrieve. Repositories limit it, to
            50 by default
        :param page: Page to retrieve
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :return: A collection of models
        :raises UnmappedPropertyError: if a name in `load` is not a relationship
        :raises InvalidConfigError: if a relationship in `load` is mapped as
            `lazy="dynamic"` or `lazy="write_only"`, or its `info` has an
            invalid `"bind_manager.load_strategy"`
        """
        ...

    async def cursor_paginated_find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: ORDER_BY | None = None,
        items_per_page: int = 50,
        cursor: str | None = None,
        *,
        load: Iterable[str] | None = None,
        find_before_cursor: bool = False,
        count_total: bool = False,
    ) -> CursorPaginatedResult[MODEL]:
        """Find models using filters and cursor based pagination. Returned results
        do include pagination metadata.

        Cursors are strings that mark the position of a row. Take them from the
        `page_info` of a page, and pass them with the same `search_params` and
        `order_by`. The other parameters can change between pages.

        E.g.

            # finds first 50 models with name = John
            page = cursor_paginated_find({"name":"John"})

            # finds the 50 models after them
            cursor_paginated_find({"name":"John"}, cursor=page.page_info.end_cursor)

            # finds last 50 models before a cursor, by creation date
            cursor_paginated_find(
                order_by=["created_at"], cursor=cursor, find_before_cursor=True
            )

        :param search_params: A mapping containing equality filters
        :param order_by: A list of columns, or tuples (column, direction). The
            primary key is always added, so values can repeat. Prefer columns that
            can't be NULL: the position of the others depends on the database, and
            some of their pages are slower
        :param items_per_page: Number of models to retrieve. Repositories limit it, to
            50 by default
        :param cursor: The cursor of a row, or None for the first page
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :param find_before_cursor: If True it will return items before the cursor,
            otherwise items after. It has no effect without a cursor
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
        ...


class SQLAlchemyRepositoryInterface(Protocol[MODEL]):
    def get(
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
        ...

    def get_many(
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
        ...

    def save(self, instance: MODEL) -> MODEL:
        """Persist a model, flushing it to the database.

        :param instance: A mapped object instance to be persisted
        :return: The model instance after being persisted
        """
        ...

    def save_many(self, instances: Iterable[MODEL]) -> list[MODEL]:
        """Persist many models, flushing them to the database.

        :param instances: The mapped objects to be persisted
        :return: The model instances after being persisted
        """
        ...

    def delete(self, instance: MODEL) -> None:
        """Deletes a model, flushing the deletion to the database.

        :param instance: The model instance
        """
        ...

    def delete_many(self, instances: Iterable[MODEL]) -> None:
        """Deletes many models, flushing the deletions to the database.

        :param instances: The model instances
        """
        ...

    def find(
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
        ...

    def stream_find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
        *,
        batch_size: int = 100,
        load: Iterable[str] | None = None,
    ) -> Generator[list[MODEL], None, None]:
        """Find models using filters, like `find()`, and yield them in lists, without
        loading them all at once. The lists come from a single query.

        E.g.

            for models in stream_find({"name": "John"}, batch_size=500):
                ...

        With a unit of work, iterate inside the transaction. With a bind, the
        stream holds a transaction and a connection until it ends: to leave the
        loop early, use `contextlib.closing()`, which releases them at once.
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
        ...

    def paginated_find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
        items_per_page: int = 50,
        page: int = 1,
        *,
        load: Iterable[str] | None = None,
    ) -> PaginatedResult[MODEL]:
        """Find models using filters and limit/offset pagination. Returned results
        do include pagination metadata.

        E.g.

            # find first 50 models with name = John
            paginated_find({"name":"John"})

            # find 50 models with name = John, skipping 2 pages (100)
            paginated_find({"name":"John"}, page=3)

            # find the first 10 models ordered by `name` column
            paginated_find(order_by=["name"], items_per_page=10)

            # find the first 10 models in reverse order of the `name` column
            paginated_find(order_by=[("name", "desc")], items_per_page=10)

        :param search_params: A mapping containing equality filters
        :param order_by:
        :param items_per_page: Number of models to retrieve. Repositories limit it, to
            50 by default
        :param page: Page to retrieve
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :return: A collection of models
        :raises UnmappedPropertyError: if a name in `load` is not a relationship
        :raises InvalidConfigError: if a relationship in `load` is mapped as
            `lazy="dynamic"` or `lazy="write_only"`, or its `info` has an
            invalid `"bind_manager.load_strategy"`
        """
        ...

    def cursor_paginated_find(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: ORDER_BY | None = None,
        items_per_page: int = 50,
        cursor: str | None = None,
        *,
        load: Iterable[str] | None = None,
        find_before_cursor: bool = False,
        count_total: bool = False,
    ) -> CursorPaginatedResult[MODEL]:
        """Find models using filters and cursor based pagination. Returned results
        do include pagination metadata.

        Cursors are strings that mark the position of a row. Take them from the
        `page_info` of a page, and pass them with the same `search_params` and
        `order_by`. The other parameters can change between pages.

        E.g.

            # finds first 50 models with name = John
            page = cursor_paginated_find({"name":"John"})

            # finds the 50 models after them
            cursor_paginated_find({"name":"John"}, cursor=page.page_info.end_cursor)

            # finds last 50 models before a cursor, by creation date
            cursor_paginated_find(
                order_by=["created_at"], cursor=cursor, find_before_cursor=True
            )

        :param search_params: A mapping containing equality filters
        :param order_by: A list of columns, or tuples (column, direction). The
            primary key is always added, so values can repeat. Prefer columns that
            can't be NULL: the position of the others depends on the database, and
            some of their pages are slower
        :param items_per_page: Number of models to retrieve. Repositories limit it, to
            50 by default
        :param cursor: The cursor of a row, or None for the first page
        :param load: Names of the relationships to load with each model, or
            paths such as `author.publisher`
        :param find_before_cursor: If True it will return items before the cursor,
            otherwise items after. It has no effect without a cursor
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
        ...
