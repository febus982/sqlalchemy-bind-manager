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

import inspect
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping
from typing import (
    Any,
    Generic,
    Literal,
    Self,
    TypeGuard,
)

from sqlalchemy import (
    ColumnElement,
    and_,
    asc,
    desc,
    func,
    or_,
    select,
    tuple_,
)
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session, class_mapper, lazyload
from sqlalchemy.orm.exc import UnmappedClassError
from sqlalchemy.sql import Select

from sqlalchemy_bind_manager._unit_of_work.base import BaseUnitOfWork
from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    InvalidModelError,
)

from .common import (
    MODEL,
    ORDER_BY,
    PRIMARY_KEY,
    CursorPaginatedResult,
    get_model_pk_names,
    validate_mapped_property,
)
from .cursors import CursorCodec, CursorPagination, StrictCursorCodec

UOW_REQUIRED_MESSAGE = (
    "Repositories need either uow=, the object yielded by transaction(), "
    "or bind=, a bind from the bind manager; not a session."
)


# The drivers of these databases drop the unread rows of a server-side cursor, with
# no error, when the connection runs another statement. Streams read all the rows
# at once there, and only create the models in batches.
UNBUFFERED_DIALECTS = {"mysql", "mariadb"}

# Set on the wrappers of public methods, so that they are not wrapped again
WRAPPED_MARK = "__sqlalchemy_bind_manager_wrapped__"


def is_mapped_class(class_: object) -> TypeGuard[type[Any]]:
    """
    :param class_: the object to check
    :return: True if it is a class mapped in SQLAlchemy
    """
    if not isinstance(class_, type):
        return False
    try:
        class_mapper(class_)
        return True
    except UnmappedClassError:
        return False


class BaseRepository(Generic[MODEL], ABC):
    _max_query_limit: int = 50
    _model: type[MODEL]
    _cursor_codec: type[CursorCodec] = StrictCursorCodec
    """Translates cursors to strings and back. A class, never instantiated."""
    _uow: BaseUnitOfWork[Any, Any, Any]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """
        Wraps the public methods of the class, inherited ones included, so
        that on a repository built with a bind each call runs in a
        transaction of its own, on a copy of the repository bound to it.
        Inside the method, `self` is that copy, and its calls join the
        transaction.

        :raises TypeError: if a public method can't run in the repository's
            kind of transaction: a sync method of an async repository, or an
            async one of a sync repository
        """
        super().__init_subclass__(**kwargs)
        for name in dir(cls):
            method = inspect.getattr_static(cls, name)
            if (
                name.startswith("_")
                or not inspect.isfunction(method)
                or getattr(method, WRAPPED_MARK, False)
            ):
                continue
            wrapper = cls._wrap_method_in_transaction(method)
            setattr(wrapper, WRAPPED_MARK, True)
            setattr(cls, name, wrapper)

    @staticmethod
    @abstractmethod
    def _wrap_method_in_transaction(
        method: Callable[..., Any],
    ) -> Callable[..., Any]:
        """
        :param method: a public method of the class
        :return: the wrapper running it in a transaction of its own on a
            repository built with a bind
        :raises TypeError: if the method can't run in this kind of
            transaction
        """

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        # Checked here because a subclass with its own constructor would raise
        # a TypeError that doesn't explain what to pass instead
        if "session" in kwargs:
            raise InvalidConfigError(UOW_REQUIRED_MESSAGE)
        return super().__new__(cls)

    def __init__(self, model_class: type[MODEL] | None = None) -> None:
        if getattr(self, "_model", None) is None and model_class is not None:
            self._model = model_class

        if getattr(self, "_model", None) is None or not is_mapped_class(self._model):
            raise InvalidModelError(
                "You need to supply a valid model class"
                " either in the `model_class` parameter"
                " or in the `_model` class property."
            )

    def _validate_mapped_property(self, property_name: str) -> None:
        """Checks if a property is mapped in the model class.

        :param property_name: The name of the property to be evaluated.
        :type property_name: str
        :raises UnmappedPropertyError: When the property is not mapped.
        """
        validate_mapped_property(self._model, property_name)

    def _filter_select(self, stmt: Select, search_params: Mapping[str, Any]) -> Select:
        """Build the query filtering clauses from submitted parameters.

        E.g.
        _filter_select(stmt, name="John") adds a `WHERE name = John` statement

        :param stmt: a Select statement
        :type stmt: Select
        :param search_params: Any keyword argument to be used as equality filter
        :type search_params: Mapping[str, Any]
        :return: The filtered query
        """
        for k, v in search_params.items():
            """
            This acts as a TypeGuard but using TypeGuard typing would break
            compatibility with python < 3.10, for the moment we prefer to ignore
            typing issues here
            """
            self._validate_mapped_property(k)
            stmt = stmt.where(getattr(self._model, k) == v)
        return stmt

    def _filter_order_by(
        self,
        stmt: Select,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]],
    ) -> Select:
        """Build the query ordering clauses from submitted parameters.

        E.g.
        `_filter_order_by(stmt, ['name'])`
            adds a `ORDER BY name` statement

        `_filter_order_by(stmt, [('name', 'asc')])`
            adds a `ORDER BY name ASC` statement

        :param stmt: a Select statement
        :param order_by: a list of columns, or tuples (column, direction)
        :return: The filtered query
        """
        _order_funcs: dict[Literal["asc", "desc"], Callable] = {
            "desc": desc,
            "asc": asc,
        }

        for value in order_by:
            if isinstance(value, str):
                self._validate_mapped_property(value)
                stmt = stmt.order_by(getattr(self._model, value))
            else:
                self._validate_mapped_property(value[0])
                stmt = stmt.order_by(
                    _order_funcs[value[1]](getattr(self._model, value[0]))
                )

        return stmt

    def _find_query(
        self,
        search_params: Mapping[str, Any] | None = None,
        order_by: Iterable[str | tuple[str, Literal["asc", "desc"]]] | None = None,
    ) -> Select:
        """Build a query with column filters and orders.

        E.g.
        q = _find_query(search_params={"name":"John"})
            finds all models with name = John

        q = _find_query(order_by=["name"])
            finds all models ordered by `name` column

        q = _find_query(order_by=[("name", "desc")])
            finds all models with reversed order by `name` column

        :param search_params: Any keyword argument to be used as equality filter
        :param order_by: a list of columns, or tuples (column, direction)
        :return: The filtered query
        """
        stmt = select(self._model)

        if search_params:
            stmt = self._filter_select(stmt, search_params)
        if order_by is not None:
            stmt = self._filter_order_by(stmt, order_by)

        return stmt

    @staticmethod
    def _check_batch_size(batch_size: int) -> None:
        """
        :param batch_size: Number of results in each batch of a stream
        :raises ValueError: if it is lower than 1
        """
        if batch_size < 1:
            # Fetching 0 results would look like the end of the stream
            raise ValueError("batch_size must be at least 1.")

    @staticmethod
    def _drops_unread_rows(session: Session) -> bool:
        """
        :param session: `session.sync_session` for async sessions
        :return: True if streams can't use a server-side cursor
        """
        return session.get_bind().dialect.name in UNBUFFERED_DIALECTS

    def _count_query(
        self,
        stmt: Select,
    ) -> Select:
        """
        :param stmt: a Select statement
        :return: the query that counts its rows, without sorting them
        """
        return select(func.count()).select_from(
            stmt.order_by(None).options(lazyload("*")).subquery()  # type: ignore
        )

    def _paginate_query_by_page(
        self,
        stmt: Select,
        items_per_page: int,
        page: int,
    ) -> Select:
        """Build the query offset and limit clauses from submitted parameters.

        :param stmt: a Select statement
        :type stmt: Select
        :param items_per_page: Number of models to retrieve, at most
            `_max_query_limit`
        :type items_per_page: int
        :param page: Page to retrieve, from 1
        :type page: int
        :return: The filtered query
        """

        _limit = self._sanitised_query_limit(items_per_page)
        # From the capped size: the requested one would skip rows between pages
        _offset = max((page - 1) * _limit, 0)
        if _offset > 0:
            stmt = stmt.offset(_offset)

        stmt = stmt.limit(_limit)

        return stmt

    def _cursor_paginated_query(
        self,
        stmt: Select,
        search_params: Mapping[str, Any] | None = None,
        order_by: ORDER_BY | None = None,
        items_per_page: int | None = None,
        cursor: str | None = None,
        *,
        find_before_cursor: bool = False,
    ) -> Select:
        """Adds the clauses to retrieve the requested slice of models, after
        or before the cursor, plus a model before the slice and one after
        the slice, to identify if previous or next results are available.

        :param stmt: a Select statement, with no order
        :param search_params: The filters already applied to the statement. Only
            used to refuse cursors made with others
        :param order_by: a list of columns, or tuples (column, direction)
        :param items_per_page: Number of models to retrieve, at most
            `_max_query_limit`, which is also the default
        :param cursor: The cursor of a row, or None for the first page
        :param find_before_cursor: If True it will return items before the cursor,
            otherwise items after. It has no effect without a cursor
        :return: The query. Its first column is the model, the second is True if
            the model is on the other side of the cursor, and the others are the
            values of its position. `_build_cursor_page()` reads its rows
        :raises InvalidCursorError: if the cursor is malformed, or was made for
            another query
        :raises InvalidConfigError: if a column of the order is a `SET` of MySQL or
            MariaDB, or an SQL expression that returns an `ENUM`
        :raises UnmappedPropertyError: if a column of the order is not mapped
        """
        return self._cursor_pagination(order_by, search_params).page_query(
            stmt,
            cursor,
            find_before_cursor,
            self._sanitised_query_limit(items_per_page),
        )

    def _build_cursor_page(
        self,
        rows: Iterable[Any],
        total_items: int | None,
        search_params: Mapping[str, Any] | None = None,
        order_by: ORDER_BY | None = None,
        items_per_page: int | None = None,
        cursor: str | None = None,
        *,
        find_before_cursor: bool = False,
    ) -> CursorPaginatedResult[MODEL]:
        """
        Makes a page from the rows of `_cursor_paginated_query()`. Pass the other
        parameters as they were passed to it.

        :param rows: every row of the query, each model only once
        :param total_items: the number of models in all the pages, or None if
            they were not counted
        :param search_params: The filters of the query
        :param order_by: a list of columns, or tuples (column, direction)
        :param items_per_page: Number of models to retrieve, at most
            `_max_query_limit`, which is also the default
        :param cursor: The cursor of a row, or None for the first page
        :param find_before_cursor: If True the page is before the cursor
        :return: the page, with its cursors
        :raises InvalidConfigError: if the codec doesn't support the type of an
            ordering column
        """
        return self._cursor_pagination(order_by, search_params).build_page(
            rows,
            total_items,
            self._sanitised_query_limit(items_per_page),
            find_before_cursor=find_before_cursor and cursor is not None,
        )

    def _cursor_pagination(
        self, order_by: ORDER_BY | None, search_params: Mapping[str, Any] | None
    ) -> CursorPagination[MODEL]:
        """
        :param order_by: a list of columns, or tuples (column, direction)
        :param search_params: The filters of the query
        :return: what makes the cursor pages of the query
        :raises UnmappedPropertyError: if a column of the order is not mapped
        """
        return CursorPagination(
            self._model,
            self._uow._bind.engine.dialect,
            self._cursor_codec,
            order_by,
            search_params,
        )

    def _sanitised_query_limit(self, limit: int | None) -> int:
        if limit is None:
            return self._max_query_limit
        return max(min(limit, self._max_query_limit), 0)

    def _model_pk(self) -> str:
        """
        Retrieves the primary key attribute from the repository model class.

        :return: the name of the attribute, which can differ from the name of
            its column
        :raises NotImplementedError: if the model has a composite primary key
        """
        names = get_model_pk_names(self._model)
        if len(names) > 1:
            raise NotImplementedError(
                f"Model `{self._model}` has a composite primary key: {', '.join(names)}"
            )
        return names[0]

    def _parse_identifier(self, identifier: PRIMARY_KEY) -> dict[str, Any]:
        """
        :param identifier: a primary key, in any form `Session.get()` accepts
        :return: the values by attribute name, in the order of the primary key
        :raises InvalidRequestError: if the identifier doesn't match the primary
            key, as `Session.get()` does
        """
        names = get_model_pk_names(self._model)
        if isinstance(identifier, dict):
            values = identifier
        else:
            keys = identifier if isinstance(identifier, (tuple, list)) else [identifier]
            values = dict(zip(names, keys)) if len(keys) == len(names) else {}
        if values.keys() != set(names):
            raise InvalidRequestError(
                f"Identifier {identifier!r} doesn't match the primary key of"
                f" model `{self._model}`: {', '.join(names)}"
            )
        return {name: values[name] for name in names}

    def _get_query(self, identifier: PRIMARY_KEY) -> Select:
        """
        :param identifier: a primary key, in any form `Session.get()` accepts
        :return: the query of the model with this primary key
        :raises InvalidRequestError: if the identifier doesn't match the primary
            key, as `Session.get()` does
        """
        return select(self._model).where(self._identifier_condition(identifier))

    def _get_many_query(self, identifiers: Iterable[PRIMARY_KEY]) -> Select:
        """
        :param identifiers: primary keys, each in any form `Session.get()` accepts
        :return: the query of the models with these primary keys
        :raises InvalidRequestError: if an identifier doesn't match the primary
            key, or if `identifiers` is a single one
        """
        if isinstance(identifiers, (str, dict)):
            # Iterating it would read each character, or name, as a primary key
            raise InvalidRequestError(
                f"Identifiers must be a list of primary keys, not {identifiers!r}"
            )
        columns = [getattr(self._model, n) for n in get_model_pk_names(self._model)]
        keys = [tuple(self._parse_identifier(i).values()) for i in identifiers]
        if len(columns) == 1:
            return select(self._model).where(columns[0].in_([key[0] for key in keys]))

        # A row whose key is all NULL is not a model
        keys = [key for key in keys if any(value is not None for value in key)]
        # An IN is preferred because SQLite refuses an OR of 1,000 conditions, but
        # it never matches a NULL, and SQLAlchemy doesn't apply the SQL functions
        # of a type to the values of a tuple
        if any(c.type.bind_expression(c) is not None for c in columns):
            in_keys, or_keys = [], keys
        else:
            in_keys = [key for key in keys if None not in key]
            or_keys = [key for key in keys if None in key]
        return select(self._model).where(
            or_(
                tuple_(*columns).in_(in_keys),
                *(self._identifier_condition(key) for key in or_keys),
            )
        )

    def _identifier_condition(self, identifier: PRIMARY_KEY) -> ColumnElement[bool]:
        """
        :param identifier: a primary key, in any form `Session.get()` accepts
        :return: the condition that selects the model with this primary key
        :raises InvalidRequestError: if the identifier doesn't match the primary
            key
        """
        return and_(
            *(
                getattr(self._model, name) == value
                for name, value in self._parse_identifier(identifier).items()
            )
        )

    def _fail_if_invalid_models(self, instances: Iterable[MODEL]) -> None:
        if any(not isinstance(x, self._model) for x in instances):
            raise InvalidModelError(
                "Cannot handle models not belonging to this repository"
            )
