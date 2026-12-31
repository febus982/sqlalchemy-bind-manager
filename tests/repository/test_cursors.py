"""The codecs that translate the position of a row to a string and back."""

import base64
import json
import re
from datetime import UTC, date, datetime, time
from decimal import Decimal
from enum import Enum, StrEnum
from uuid import UUID

import pytest

from sqlalchemy_bind_manager._repository.cursors.codecs import (
    CursorPosition,
    LooseCursorCodec,
    StrictCursorCodec,
    to_text,
)
from sqlalchemy_bind_manager.exceptions import InvalidConfigError, InvalidCursorError


class DriverUUID(UUID):
    """As the one asyncpg returns."""


class Color(Enum):
    RED = "red"


class TextColor(StrEnum):
    RED = "red"


VALUES = [
    None,
    True,
    False,
    0,
    -(10**30),
    "",
    'é"\n',
    UUID(int=1),
    date(2026, 5, 1),
    datetime(2026, 5, 1, 1, 2, 3, 4),
    datetime(2026, 5, 1, tzinfo=UTC),
    time(1, 2, 3),
    Decimal("1.10"),
]

both_codecs = pytest.mark.parametrize("codec", [StrictCursorCodec, LooseCursorCodec])


def to_cursor(content: str) -> str:
    return base64.urlsafe_b64encode(content.encode()).decode().rstrip("=")


def to_content(cursor: str) -> str:
    return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()


@pytest.mark.parametrize(
    ("codec", "query"), [(StrictCursorCodec, "abc"), (LooseCursorCodec, None)]
)
@pytest.mark.parametrize("value", VALUES)
def test_round_trip(value, codec, query):
    cursor = codec.encode(CursorPosition(values=(value, 1), query="abc"))
    assert re.fullmatch(r"[A-Za-z0-9_-]+", cursor)  # safe in a URL, no padding

    decoded = codec.decode(cursor)
    assert decoded == CursorPosition(values=(value, 1), query=query)
    assert type(decoded.values[0]) is type(value)


@both_codecs
def test_uuid_subclass(codec):
    position = CursorPosition(values=(DriverUUID(int=5),), query="abc")
    [value] = codec.decode(codec.encode(position)).values
    assert value == UUID(int=5)


unsupported = pytest.mark.parametrize(
    "value", [1.5, b"a", Color.RED, TextColor.RED, object()]
)


@unsupported
def test_unsupported_type_has_no_text(value):
    with pytest.raises(InvalidConfigError, match=type(value).__name__):
        to_text(value)


@both_codecs
@unsupported
def test_unsupported_type(codec, value):
    with pytest.raises(InvalidConfigError) as error:
        codec.encode(CursorPosition(values=(value,), query="abc"))
    assert type(value).__name__ in str(error.value)
    assert "_cursor_codec" in str(error.value)


def test_loose_cursor_has_no_hash():
    position = CursorPosition(values=(1,), query="abc")
    assert "abc" in to_content(StrictCursorCodec.encode(position))
    assert "abc" not in to_content(LooseCursorCodec.encode(position))


@pytest.mark.parametrize(
    "cursor",
    [
        LooseCursorCodec.encode(CursorPosition(values=(1,), query="abc")),
        to_cursor('{"v": [["int", "1"]], "q": null}'),
    ],
)
def test_strict_refuses_a_cursor_without_hash(cursor):
    """Or a client could skip the check by removing it."""
    assert LooseCursorCodec.decode(cursor).values == (1,)
    with pytest.raises(InvalidCursorError):
        StrictCursorCodec.decode(cursor)


def test_strict_refuses_to_encode_without_hash():
    with pytest.raises(ValueError, match="query"):
        StrictCursorCodec.encode(CursorPosition(values=(1,), query=None))


def test_loose_accepts_a_strict_cursor():
    cursor = StrictCursorCodec.encode(CursorPosition(values=(1,), query="abc"))
    assert LooseCursorCodec.decode(cursor) == CursorPosition(values=(1,), query=None)


@both_codecs
@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "!!",
        "YW!!Jj",
        "é",
        *map(
            to_cursor,
            [
                "not json",
                "[]",
                "{}",
                '{"v": 1, "q": "a"}',
                '{"v": [["int", "x"]], "q": "a"}',
                '{"v": [["nope", "1"]], "q": "a"}',
                '{"v": [["bool", "x"]], "q": "a"}',
                '{"v": [["decimal", "x"]], "q": "a"}',
                '{"v": [["int", 1]], "q": "a"}',
                '{"v": [["str", 1]], "q": "a"}',
                '{"v": [["str"]], "q": "a"}',
                "[" * 100_000,
                json.dumps({"v": [["int", "9" * 5_000]], "q": "a"}),
            ],
        ),
    ],
    ids=lambda value: value[:20] if isinstance(value, str) else None,
)
def test_malformed(codec, cursor):
    with pytest.raises(InvalidCursorError):
        codec.decode(cursor)


def test_malformed_hash():
    with pytest.raises(InvalidCursorError):
        StrictCursorCodec.decode(to_cursor('{"v": [], "q": 1}'))
