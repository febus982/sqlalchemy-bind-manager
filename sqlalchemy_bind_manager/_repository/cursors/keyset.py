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

from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Any

from sqlalchemy import ColumnElement, and_, case, false, literal, or_


class NullOrder(Enum):
    """How a database sorts NULL, compared with the other values."""

    LOWEST = auto()
    HIGHEST = auto()
    UNKNOWN = auto()


_NULL_ORDERS = {
    "sqlite": NullOrder.LOWEST,
    "mysql": NullOrder.LOWEST,
    "mariadb": NullOrder.LOWEST,
    "mssql": NullOrder.LOWEST,
    "postgresql": NullOrder.HIGHEST,
    "oracle": NullOrder.HIGHEST,
}


def null_order(dialect_name: str) -> NullOrder:
    """
    :param dialect_name: the name of a SQLAlchemy dialect
    :return: how its database sorts NULL
    """
    return _NULL_ORDERS.get(dialect_name, NullOrder.UNKNOWN)


@dataclass(frozen=True)
class OrderColumn:
    """A column of the order of a query."""

    column: ColumnElement[Any]
    descending: bool
    nullable: bool
    position: ColumnElement[Any] | None = None
    """
    What to compare instead of the column, if the database sorts the column in
    another way than it compares it.
    """

    @property
    def compared(self) -> ColumnElement[Any]:
        """The expression to compare with the value of a cursor."""
        return self.column if self.position is None else self.position


def reverse(order: Sequence[OrderColumn]) -> list[OrderColumn]:
    """
    :param order: every ordering column
    :return: the same columns, in the opposite directions
    """
    return [replace(item, descending=not item.descending) for item in order]


def order_clauses(
    order: Sequence[OrderColumn], nulls: NullOrder
) -> list[ColumnElement[Any]]:
    """
    :param order: every ordering column
    :param nulls: how the database sorts NULL. If unknown, NULL is sorted
        explicitly as the highest value, which doesn't use indexes
    :return: the `ORDER BY` clauses
    """
    clauses: list[ColumnElement[Any]] = []
    for item in order:
        keys: list[ColumnElement[Any]] = [item.column]
        if item.nullable and nulls is NullOrder.UNKNOWN:
            keys.insert(0, case((item.column.is_(None), 1), else_=0))
        clauses += [key.desc() if item.descending else key.asc() for key in keys]
    return clauses


def rows_after(
    order: Sequence[OrderColumn],
    values: Sequence[Any],
    nulls: NullOrder,
    *,
    inclusive: bool = False,
) -> ColumnElement[bool]:
    """
    Selects the rows after a position. After `(1, 2)`, in the order `a, b`:

    `a >= 1 AND (a > 1 OR a = 1 AND b > 2)`

    - `a > 1 OR a = 1 AND b > 2` selects the right rows: those with a larger `a`,
      whatever their `b`, and those with the same `a` and a larger `b`. A shorter
      `a >= 1 AND b > 2` would lose `(2, 1)`.
    - `a >= 1` doesn't change the result, but makes the database use the index to
      start from the position. From the `OR` alone, SQLite and PostgreSQL read the
      index from its start.

    :param order: every ordering column. Together they must identify a row, or
        those with the same values are skipped
    :param values: the values of the position, one for each column
    :param nulls: how the database sorts NULL
    :param inclusive: if True, the row at the position is selected too
    :return: the condition
    """
    # Built from the last column, without true and false constants, which not every
    # database accepts. None means that no row matches
    condition: ColumnElement[bool] | None = None
    for i, (item, value) in reversed([*enumerate(zip(order, values, strict=True))]):
        parts = _beyond(item, value, nulls)
        if condition is not None:
            parts.append(and_(_same(item, value), condition))
        elif inclusive and i == len(order) - 1:
            parts.append(_same(item, value))
        condition = or_(*parts) if parts else None
    if condition is None:
        return false()

    first, value = order[0], values[0]
    if (len(order) > 1 or inclusive) and not (
        value is None or _nulls_follow(first, nulls)
    ):
        # The `a >= 1` of the docstring, for the index
        limit = _parameter(first, value)
        bound = first.compared <= limit if first.descending else first.compared >= limit
        condition = and_(bound, condition)
    return condition


def _nulls_follow(item: OrderColumn, nulls: NullOrder) -> bool:
    """
    :param item: an ordering column
    :param nulls: how the database sorts NULL
    :return: True if the column has NULL values after all the others
    """
    return item.nullable and (nulls is not NullOrder.LOWEST) != item.descending


def _beyond(
    item: OrderColumn, value: Any, nulls: NullOrder
) -> list[ColumnElement[bool]]:
    """
    :param item: an ordering column
    :param value: its value at the position
    :param nulls: how the database sorts NULL
    :return: the conditions of the rows whose value comes after it, any of which
        is enough
    """
    column = item.compared
    if value is None:
        return [] if _nulls_follow(item, nulls) else [column.is_not(None)]
    limit = _parameter(item, value)
    beyond = column < limit if item.descending else column > limit
    return [beyond, column.is_(None)] if _nulls_follow(item, nulls) else [beyond]


def _same(item: OrderColumn, value: Any) -> ColumnElement[bool]:
    """
    :param item: an ordering column
    :param value: its value at the position
    :return: the condition of the rows with the same value
    """
    if value is None:
        return item.compared.is_(None)
    return item.compared == _parameter(item, value)


def _parameter(item: OrderColumn, value: Any) -> ColumnElement[Any]:
    """
    :param item: an ordering column
    :param value: a value of the column
    :return: the value as a parameter: SQLAlchemy refuses to compare a column with
        a plain True or False by `<` and `>`
    """
    return literal(value, item.compared.type)
