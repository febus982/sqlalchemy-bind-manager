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

from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from typing import Any, Generic, Literal

from sqlalchemy import (
    Column,
    ColumnElement,
    Dialect,
    Enum,
    Integer,
    Join,
    Table,
    TypeDecorator,
    and_,
    cast,
    literal,
    or_,
    select,
)
from sqlalchemy.exc import CompileError
from sqlalchemy.orm import Mapper, aliased, class_mapper
from sqlalchemy.sql import Select
from sqlalchemy.types import TypeEngine

from sqlalchemy_bind_manager.exceptions import InvalidConfigError, InvalidCursorError

from ..common import (
    MODEL,
    ORDER_BY,
    CursorPaginatedResult,
    get_model_pk_names,
    validate_mapped_property,
)
from ..result_presenters import CursorPaginatedResultPresenter
from .codecs import CursorCodec, CursorPosition
from .keyset import OrderColumn, null_order, order_clauses, reverse, rows_after
from .query_hash import Order, query_hash

# The column of cursor pages that tells the rows on the other side of the cursor
OTHER_SIDE = "cursor_other_side"


def preserves_not_null(selectable: object) -> bool:
    """
    :param selectable: what a model is mapped to
    :return: True if a NOT NULL column never returns a NULL: in a table, and in
        inner joins of tables, as in joined inheritance. Outer joins and queries
        can return one
    """
    if isinstance(selectable, Join):
        return (
            not (selectable.isouter or selectable.full)
            and preserves_not_null(selectable.left)
            and preserves_not_null(selectable.right)
        )
    return isinstance(selectable, Table)


def full_order(model_class: type, order_by: ORDER_BY | None) -> Order:
    """
    :param model_class: the model of the query
    :param order_by: a list of columns, or tuples (column, direction)
    :return: the columns with their directions, followed by the primary key
        columns that are not among them, in the direction of the last one.
        Together they identify a row, also when the values repeat
    :raises UnmappedPropertyError: if a column is not mapped
    """
    directions: dict[str, Literal["asc", "desc"]] = {"asc": "asc", "desc": "desc"}
    order: dict[str, Literal["asc", "desc"]] = {}
    direction: Literal["asc", "desc"] = "asc"
    for value in order_by or ():
        name, text = (value, "asc") if isinstance(value, str) else value
        validate_mapped_property(model_class, name)
        direction = directions[text]
        # Sorting again by the same column has no effect
        order.setdefault(name, direction)
    for name in get_model_pk_names(model_class):
        order.setdefault(name, direction)
    return tuple(order.items())


class CursorPagination(Generic[MODEL]):
    """
    Makes the cursor pages of a query: the statement of a page, and the page from
    its rows. It does no I/O, so sync and async repositories share it.
    """

    def __init__(
        self,
        model_class: type[MODEL],
        dialect: Dialect,
        codec: type[CursorCodec],
        order_by: ORDER_BY | None,
        search_params: Mapping[str, Any] | None,
    ) -> None:
        """
        :param model_class: the model of the query
        :param dialect: the dialect of the database
        :param codec: translates the positions of the rows to cursors, and back
        :param order_by: a list of columns, or tuples (column, direction)
        :param search_params: the filters of the query. Only used to refuse the
            cursors made with others
        :raises UnmappedPropertyError: if a column of the order is not mapped
        """
        self._model = model_class
        self._dialect = dialect
        self._codec = codec
        self._order = full_order(model_class, order_by)
        self._search_params = search_params

    def page_query(
        self,
        stmt: Select,
        cursor: str | None,
        find_before_cursor: bool,
        items_per_page: int,
    ) -> Select:
        """
        :param stmt: a Select statement, with no order
        :param cursor: the cursor of a row, or None for the first page
        :param find_before_cursor: True for the page before the cursor
        :param items_per_page: the maximum number of models in the page
        :return: the query of the page, a model before it and one after it. Its
            first column is the model, the second is True if the model is on the
            other side of the cursor, and the others are the values of its
            position
        :raises InvalidCursorError: if the cursor is malformed, or was made for
            another query
        :raises InvalidConfigError: if a column of the order is a `SET` of MySQL or
            MariaDB, or an SQL expression that returns an `ENUM`
        """
        columns = [
            OrderColumn(
                getattr(self._model, name),
                descending=direction == "desc",
                nullable=self._is_nullable(name),
                position=self._enum_position(name),
            )
            for name, direction in self._order
        ]
        nulls = null_order(self._dialect.name)
        # Read from the database, and not from the models: those already in the
        # session keep the values they were given, before any rounding
        values_columns = [
            item.compared.label(f"cursor_value_{i}") for i, item in enumerate(columns)
        ]
        limit = items_per_page + 1  # One more tells if there is another page

        names = get_model_pk_names(self._model)
        if self._nullable_pk_names() == names:
            # SQLAlchemy returns None, not a model, for a row whose key is all NULL
            stmt = stmt.where(
                or_(*(getattr(self._model, name).is_not(None) for name in names))
            )

        if cursor is None:
            return (
                stmt.add_columns(literal(False).label(OTHER_SIDE), *values_columns)
                .order_by(*order_clauses(columns, nulls))
                .limit(limit)
            )

        values = self._decode_cursor(cursor)
        ahead, behind = columns, reverse(columns)
        if find_before_cursor:
            ahead, behind = behind, ahead
        previous_query = (
            stmt.add_columns(literal(True).label(OTHER_SIDE))
            .where(rows_after(behind, values, nulls, inclusive=True))
            .order_by(*order_clauses(behind, nulls))
            .limit(1)
            .subquery("previous")
        )
        page_query = (
            stmt.add_columns(literal(False).label(OTHER_SIDE))
            .where(rows_after(ahead, values, nulls))
            .order_by(*order_clauses(ahead, nulls))
            .limit(limit)
            .subquery("slice")
        )
        rows = (
            select(previous_query)
            .union_all(select(page_query))
            .subquery("cursor_pagination")
        )
        page = aliased(self._model, rows)
        # Selects the model, not the alias, so that loader options apply to it
        return (
            select(self._model, rows.c[OTHER_SIDE], *values_columns)
            .select_from(self._model)
            .join(page, self._pk_join_condition(page))
            .order_by(*order_clauses(columns, nulls))
        )

    def build_page(
        self,
        rows: Iterable[Any],
        total_items: int | None,
        items_per_page: int,
        find_before_cursor: bool,
    ) -> CursorPaginatedResult[MODEL]:
        """
        :param rows: every row of `page_query()`, each model only once
        :param total_items: the number of models in all the pages, or None if
            they were not counted
        :param items_per_page: the maximum number of models in the page
        :param find_before_cursor: True if the page is before a cursor
        :return: the page, with its cursors
        :raises InvalidConfigError: if the codec doesn't support the type of an
            ordering column
        """
        query = self._query_hash()
        to_stored = [self._enum_converter(name) for name, _ in self._order]

        def encode_cursor(values: tuple[Any, ...]) -> str:
            stored = tuple(
                convert(value) if convert and value is not None else value
                for convert, value in zip(to_stored, values)
            )
            return self._codec.encode(CursorPosition(stored, query))

        return CursorPaginatedResultPresenter.build_result(
            rows=[(model, side, tuple(values)) for model, side, *values in rows],
            total_items=total_items,
            items_per_page=items_per_page,
            find_before_cursor=find_before_cursor,
            encode_cursor=encode_cursor,
        )

    def _decode_cursor(self, cursor: str) -> tuple[Any, ...]:
        """
        :param cursor: a cursor, which can come from outside the application
        :return: the values of the position, one for each ordering column
        :raises InvalidCursorError: if the cursor is malformed, or was made for
            another query
        """
        position = self._codec.decode(cursor)
        if position.query is not None and position.query != self._query_hash():
            raise InvalidCursorError(
                "The cursor was made for another query: the model, `search_params`"
                " and `order_by` must be those of the call that returned it."
            )
        if len(position.values) != len(self._order) or not all(
            self._accepts_value(name, value)
            for (name, _), value in zip(self._order, position.values)
        ):
            raise InvalidCursorError(
                "The values of the cursor don't match the ordering columns:"
                " `order_by` must be that of the call that returned it."
            )
        return position.values

    def _query_hash(self) -> str | None:
        """
        :return: the hash of the query, or None if the codec doesn't use it
        """
        if not getattr(self._codec, "uses_query_hash", True):
            return None
        return query_hash(self._model, self._search_params, self._order)

    def _database_type(self, column: ColumnElement[Any]) -> TypeEngine[Any]:
        """
        :param column: a column
        :return: its type in the database: `with_variant()` can
            choose another one
        """
        return column.type.dialect_impl(self._dialect)

    def _enum_converter(self, name: str) -> Callable[[Any], Any] | None:
        """
        Cursors contain the text that the database stores for an enum, which is the
        name of the member or, with `values_callable`, any other text. A codec
        knows neither the class of the enum nor this text.

        :param name: the name of a column attribute
        :return: what converts the members of its enum to the stored text, or None
            if the column is not an enum, or is sorted by `_enum_position()`
        """
        column = class_mapper(self._model).column_attrs[name].columns[0]
        column_type = self._database_type(column)
        if not isinstance(column_type, Enum) or self._enum_position(name) is not None:
            return None
        return column_type.bind_processor(self._dialect)

    def _enum_position(self, name: str) -> ColumnElement[Any] | None:
        """
        MySQL and MariaDB sort `ENUM` and `SET` columns by position, but compare them
        as text: `level > 'low'` would miss rows. Reading the position from the
        database is right also if the model has the values in another order.

        :param name: the name of a column attribute
        :return: the position of the value of an `ENUM`, or None if the column is
            sorted and compared in the same way
        :raises InvalidConfigError: if it is a `SET`, or an SQL expression, whose
            values can be text without a position
        """
        if self._dialect.name not in ("mysql", "mariadb"):
            return None
        column = class_mapper(self._model).column_attrs[name].columns[0]
        try:
            sql_type = self._database_type(column).compile(dialect=self._dialect)
        except CompileError:
            return None  # An SQL expression whose type is unknown
        if not sql_type.upper().startswith(("ENUM", "SET")):
            return None
        is_table_column = isinstance(getattr(column, "table", None), Table)
        if is_table_column and sql_type.upper().startswith("ENUM"):
            return cast(getattr(self._model, name), Integer)
        raise InvalidConfigError(
            f"Cursor pages can't be ordered by `{name}`: MySQL and MariaDB sort SET"
            " columns by position, but compare them as text, so rows would be lost."
            " ENUM is only supported for the columns of a table. Order by other"
            " columns, or use `paginated_find()`."
        )

    def _accepts_value(self, name: str, value: Any) -> bool:
        """
        :param name: the name of a column attribute
        :param value: a value from a cursor
        :return: False if the column can't have this value
        """
        if value is None:
            return self._is_nullable(name)
        column = class_mapper(self._model).column_attrs[name].columns[0]
        column_type = self._database_type(column)
        if self._enum_position(name) is not None:
            # An `ENUM` has up to 65,535 values. A bool is also an int
            return type(value) is int and 0 <= value <= 65_535
        if isinstance(column_type, Enum):
            # The text that the database stores, see `_enum_converter()`
            return isinstance(value, str) and value in column_type.enums
        if not isinstance(column, Column):
            # The driver can return another type for an SQL expression
            return True
        return self._is_of_python_type(column_type, value)

    @staticmethod
    def _is_of_python_type(column_type: TypeEngine[Any], value: Any) -> bool:
        """
        :param column_type: the type of a table column
        :param value: a value from a cursor, not None
        :return: False if the column type returns values of another Python type
        """
        try:
            python_type = column_type.python_type
        except NotImplementedError:
            return True
        if isinstance(column_type, TypeDecorator) or python_type is object:
            # The values are of the type the application chose
            return True
        if isinstance(value, (bool, datetime)):
            # They are also an `int` and a `date`, which databases refuse or convert
            return isinstance(value, python_type) and python_type not in (int, date)
        return isinstance(value, python_type)

    def _is_nullable(self, name: str) -> bool:
        """
        :param name: the name of a column attribute
        :return: False if it can't be NULL. An SQL expression doesn't tell
        """
        mapper: Mapper = class_mapper(self._model)
        column = mapper.column_attrs[name].columns[0]
        return (
            not preserves_not_null(mapper.persist_selectable)
            or not isinstance(column, Column)
            or bool(column.nullable)
        )

    def _nullable_pk_names(self) -> list[str]:
        """
        :return: the primary key attributes that can be NULL
        """
        return [n for n in get_model_pk_names(self._model) if self._is_nullable(n)]

    def _pk_join_condition(self, page: Any) -> ColumnElement[bool]:
        """
        :param page: an alias of the model, for the rows of a cursor page
        :return: the `ON` condition of the join between the model and the page,
            which compares their primary keys
        """
        nullable_names = self._nullable_pk_names()
        conditions = []
        for name in get_model_pk_names(self._model):
            key, page_key = getattr(self._model, name), getattr(page, name)
            if name in nullable_names:
                # `NULL = NULL` is not true, and would drop the model from the page
                conditions.append(key.is_not_distinct_from(page_key))
            else:
                conditions.append(key == page_key)
        return and_(*conditions)
