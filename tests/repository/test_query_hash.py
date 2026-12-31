"""The hash that ties a cursor to the query it was made for."""

import re
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum, Flag

import pytest

from sqlalchemy_bind_manager._repository.cursors.query_hash import query_hash

ORDER = (("id", "asc"),)


class Item:
    pass


class Color(Enum):
    RED = "red"
    BLUE = "blue"


class Permission(Flag):
    READ = 1
    WRITE = 2


def filters_hash(search_params):
    return query_hash(Item, search_params, ORDER)


def test_shape():
    assert re.fullmatch("[0-9a-f]{32}", filters_hash({"name": "a"}))


def test_same_in_every_process():
    """Changing this value invalidates the cursors clients hold."""
    assert filters_hash({"name": "a", "n": 1}) == "6153df856fc56875c47ec150ba3eb89e"


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        (None, {}),
        ({"a": Decimal("1.0")}, {"a": Decimal("1.00")}),
        ({"a": Decimal("100")}, {"a": Decimal("1E+2")}),
        (
            {"a": datetime(2026, 5, 1, 10, tzinfo=UTC)},
            {"a": datetime(2026, 5, 1, 12, tzinfo=timezone(timedelta(hours=2)))},
        ),
        # Of an unknown type: a cursor must not be refused by mistake
        ({"a": object()}, {"a": object()}),
    ],
)
def test_equal(one, other):
    assert filters_hash(one) == filters_hash(other)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ({"a": 1}, {"a": 2}),
        ({"a": 1}, {"b": 1}),
        ({"a": 1}, {}),
        ({"a": 1}, {"a": "1"}),
        ({"a": 1}, {"a": True}),
        ({"a": None}, {"a": "None"}),
        ({"a": None}, {"a": ""}),
        ({"a": 1.5}, {"a": 2.5}),
        ({"a": Color.RED}, {"a": Color.BLUE}),
        ({"a": Color.RED}, {"a": "red"}),
        ({"a": Decimal("0." + "1" * 39)}, {"a": Decimal("0." + "1" * 40)}),
        ({"a": object()}, {"b": object()}),
    ],
)
def test_different(one, other):
    assert filters_hash(one) != filters_hash(other)


def test_enum_member_without_a_name():
    """The combination of no flags has none."""
    assert filters_hash({"a": Permission(0)}) == filters_hash({"a": object()})


def test_extreme_datetime():
    """It has no equivalent in UTC."""
    value = datetime.max.replace(tzinfo=timezone(timedelta(hours=-1)))
    assert filters_hash({"a": value}) != filters_hash({"a": datetime.max})


@pytest.mark.parametrize("value", ["NaN", "-Infinity"])
def test_special_decimals(value):
    assert filters_hash({"a": Decimal(value)}) == filters_hash({"a": Decimal(value)})


@pytest.mark.parametrize(
    "order",
    [
        (("name", "asc"),),
        (("id", "desc"),),
        (("id", "asc"), ("name", "asc")),
        (("name", "asc"), ("id", "asc")),
    ],
)
def test_order(order):
    assert query_hash(Item, None, order) != query_hash(Item, None, ORDER)


def test_model():
    other_module = type("Item", (), {"__module__": "elsewhere"})
    assert query_hash(other_module, None, ORDER) == query_hash(Item, None, ORDER)
    assert query_hash(Color, None, ORDER) != query_hash(Item, None, ORDER)
