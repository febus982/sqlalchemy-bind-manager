"""The conditions and the order of cursor pages, without a repository."""

from itertools import product

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, insert, select

from sqlalchemy_bind_manager._repository.cursors.keyset import (
    NullOrder,
    OrderColumn,
    null_order,
    order_clauses,
    reverse,
    rows_after,
)

table = Table(
    "t",
    MetaData(),
    Column("id", Integer, primary_key=True),
    Column("a", Integer),
    Column("b", Integer),
)


@pytest.fixture(scope="module")
def connection():
    """18 rows: every pair of values, NULL included, twice."""
    engine = create_engine("sqlite://")
    pairs = [*product((None, 1, 2), repeat=2)] * 2
    with engine.connect() as connection:
        table.metadata.create_all(connection)
        connection.execute(insert(table), [{"a": a, "b": b} for a, b in pairs])
        yield connection
    engine.dispose()


@pytest.mark.parametrize("nulls", [NullOrder.LOWEST, NullOrder.UNKNOWN])
@pytest.mark.parametrize("directions", [*product((False, True), repeat=3)])
def test_every_position(connection, directions, nulls):
    """From any row, the rows after and before it are exactly the others."""
    order = [
        OrderColumn(table.c.a, directions[0], nullable=True),
        OrderColumn(table.c.b, directions[1], nullable=True),
        OrderColumn(table.c.id, directions[2], nullable=False),
    ]

    def ids(order, condition=None):
        stmt = select(table.c.id).order_by(*order_clauses(order, nulls))
        if condition is not None:
            stmt = stmt.where(condition)
        return connection.execute(stmt).scalars().all()

    stmt = select(table.c.a, table.c.b, table.c.id)
    rows = connection.execute(stmt.order_by(*order_clauses(order, nulls))).all()
    expected = [row.id for row in rows]
    assert len(expected) == 18
    before = reverse(order)
    assert ids(before) == expected[::-1]
    for i, row in enumerate(rows):
        assert ids(order, rows_after(order, row, nulls)) == expected[i + 1 :]
        assert ids(order, rows_after(order, row, nulls, inclusive=True)) == expected[i:]
        assert ids(before, rows_after(before, row, nulls)) == expected[:i][::-1]


def sql(expression) -> str:
    compiled = expression.compile(compile_kwargs={"literal_binds": True})
    return str(compiled).replace("t.", "").replace("\n", "")


ID = OrderColumn(table.c.id, descending=False, nullable=False)
A = OrderColumn(table.c.a, descending=False, nullable=False)
A_DESC = OrderColumn(table.c.a, descending=True, nullable=False)
NULLABLE_A = OrderColumn(table.c.a, descending=False, nullable=True)


@pytest.mark.parametrize(
    ("order", "nulls", "expected"),
    [
        ([ID], NullOrder.HIGHEST, "id > 1"),
        (
            [A, ID],
            NullOrder.HIGHEST,
            "a >= 1 AND (a > 1 OR a = 1 AND id > 2)",
        ),
        (
            [A_DESC, ID],
            NullOrder.LOWEST,
            "a <= 1 AND (a < 1 OR a = 1 AND id > 2)",
        ),
        # The rows with a NULL come first, so they are already excluded
        (
            [NULLABLE_A, ID],
            NullOrder.LOWEST,
            "a >= 1 AND (a > 1 OR a = 1 AND id > 2)",
        ),
        # They are still to come, and `a >= 1` would exclude them
        (
            [NULLABLE_A, ID],
            NullOrder.HIGHEST,
            "a > 1 OR a IS NULL OR a = 1 AND id > 2",
        ),
        (
            [NULLABLE_A, ID],
            NullOrder.UNKNOWN,
            "a > 1 OR a IS NULL OR a = 1 AND id > 2",
        ),
    ],
)
def test_condition(order, nulls, expected):
    assert sql(rows_after(order, (1, 2)[: len(order)], nulls)) == expected


def test_one_column_inclusive():
    condition = rows_after([ID], (1,), NullOrder.LOWEST, inclusive=True)
    assert sql(condition) == "id >= 1 AND (id > 1 OR id = 1)"


def test_nothing_after_the_last_null():
    condition = rows_after([NULLABLE_A], (None,), NullOrder.HIGHEST)
    assert sql(condition) == "false"


@pytest.mark.parametrize(
    ("column", "nulls", "expected"),
    [
        (NULLABLE_A, NullOrder.LOWEST, ["a ASC"]),
        (NULLABLE_A, NullOrder.HIGHEST, ["a ASC"]),
        (A_DESC, NullOrder.UNKNOWN, ["a DESC"]),
        (
            NULLABLE_A,
            NullOrder.UNKNOWN,
            ["CASE WHEN (a IS NULL) THEN 1 ELSE 0 END ASC", "a ASC"],
        ),
    ],
)
def test_order_is_forced_only_when_needed(column, nulls, expected):
    assert [sql(clause) for clause in order_clauses([column], nulls)] == expected


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        ("sqlite", NullOrder.LOWEST),
        ("mysql", NullOrder.LOWEST),
        ("mariadb", NullOrder.LOWEST),
        ("mssql", NullOrder.LOWEST),
        ("postgresql", NullOrder.HIGHEST),
        ("oracle", NullOrder.HIGHEST),
        ("other", NullOrder.UNKNOWN),
    ],
)
def test_null_order(dialect, expected):
    assert null_order(dialect) is expected
