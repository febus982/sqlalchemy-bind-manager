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

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from typing import Any, ClassVar, Protocol
from uuid import UUID

from sqlalchemy_bind_manager.exceptions import InvalidConfigError, InvalidCursorError


@dataclass(frozen=True)
class CursorPosition:
    """The position of a row in the results of a query."""

    values: tuple[Any, ...]
    """
    The values of the row in the ordering columns, followed by those of the
    primary key columns that are not among them. The value of an `Enum` column is
    the text that the database stores, not the member, or its position if it is a
    native `ENUM` of MySQL or MariaDB.
    """
    query: str | None
    """
    A hash of the query the position belongs to: its model, filters and order.
    Only compared with the one of the call, never used to build the query. A
    codec that decodes it to None disables the comparison. It is None when
    encoding with a codec that has `uses_query_hash = False`.
    """


class CursorCodec(Protocol):
    """
    Translates the position of a row to the string given to callers, and back.

    Set the class, not an instance, as `_cursor_codec` of a repository. Its
    methods must not do I/O, so that it works in sync and async repositories.

    A codec that doesn't use the hash of the query can set the class attribute
    `uses_query_hash = False`: the repository then never computes it, and
    `CursorPosition.query` is None. Without the attribute, it is computed.
    """

    @classmethod
    def encode(cls, position: CursorPosition) -> str:
        """
        :param position: the position of a row
        :return: the cursor
        """
        ...

    @classmethod
    def decode(cls, cursor: str) -> CursorPosition:
        """
        :param cursor: a cursor, which can come from outside the application
        :return: the position it was encoded from
        :raises InvalidCursorError: if the cursor is malformed
        """
        ...


# Subclasses come before their parents: a `bool` is an `int`, and a `datetime`
# is a `date`
_KINDS: list[tuple[type, str, Callable[[Any], str]]] = [
    (type(None), "none", lambda value: ""),
    (bool, "bool", lambda value: "true" if value else "false"),
    (int, "int", str),
    (str, "str", str),
    (UUID, "uuid", str),
    (datetime, "datetime", datetime.isoformat),
    (date, "date", date.isoformat),
    (time, "time", time.isoformat),
    (Decimal, "decimal", str),
]

_PARSERS: dict[str, Callable[[str], Any]] = {
    "none": {"": None}.__getitem__,
    "bool": {"true": True, "false": False}.__getitem__,
    "int": int,
    "str": str,
    "uuid": UUID,
    "datetime": datetime.fromisoformat,
    "date": date.fromisoformat,
    "time": time.fromisoformat,
    "decimal": Decimal,
}


def _unsupported_type(value: object) -> InvalidConfigError:
    """
    :param value: a value that cursors can't contain
    :return: the error to raise
    """
    return InvalidConfigError(
        f"Cursors can't contain values of type `{type(value).__name__}`."
        " Order by other columns, or set a codec that supports it as"
        " `_cursor_codec` of the repository."
    )


def to_text(value: object) -> tuple[str, str]:
    """
    :param value: a value of a row or of a filter
    :return: the kind of the value and its text, the same in every process
    :raises InvalidConfigError: if its type is not supported
    """
    if isinstance(value, Enum):
        # Enum columns are supported, but their members don't get here:
        # `CursorPagination` first converts them to the text that the database
        # stores, or to their position, because only the column knows them. The
        # others are refused: they would be decoded as their value, and not as the
        # member
        raise _unsupported_type(value)
    for value_type, kind, convert in _KINDS:
        if isinstance(value, value_type):
            return kind, convert(value)
    raise _unsupported_type(value)


class LooseCursorCodec:
    """
    A codec whose cursors contain only the values of the position, so nothing
    checks that the query is the one they were made for.

    It allows changing the filters between pages. If the order changes to
    columns of the same types, or in another direction, the pages are wrong with
    no error.

    Cursors are not secret, nor protected from changes: anyone can decode them.
    """

    uses_query_hash: ClassVar[bool] = False

    @classmethod
    def encode(cls, position: CursorPosition) -> str:
        """
        :param position: the position of a row
        :return: the cursor, safe to use in a URL
        :raises InvalidConfigError: if the type of a value is not supported
        """
        content = json.dumps(cls._to_content(position), separators=(",", ":"))
        return base64.urlsafe_b64encode(content.encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, cursor: str) -> CursorPosition:
        """
        :param cursor: a cursor
        :return: the position it was encoded from
        :raises InvalidCursorError: if the cursor is malformed
        """
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            # `urlsafe_b64decode()` would ignore the invalid characters
            text = base64.b64decode(padded, altchars=b"-_", validate=True)
            return cls._from_content(json.loads(text))
        except (
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
            RecursionError,
        ) as e:
            raise InvalidCursorError("The cursor is malformed.") from e

    @classmethod
    def _to_content(cls, position: CursorPosition) -> dict[str, Any]:
        """
        :param position: the position of a row
        :return: what the cursor contains
        :raises InvalidConfigError: if the type of a value is not supported
        """
        return {"v": [to_text(value) for value in position.values]}

    @classmethod
    def _from_content(cls, content: Any) -> CursorPosition:
        """
        :param content: what a cursor contains, which can be any JSON value. A hash
            of the query, as in the cursors of `StrictCursorCodec`, is ignored
        :return: the position, with no hash of the query
        :raises ValueError: or another error that `decode()` catches, if the content
            is wrong
        """
        values = []
        for kind, text in content["v"]:
            if not isinstance(text, str):
                raise TypeError("The text of a value is not a string")
            values.append(_PARSERS[kind](text))
        return CursorPosition(values=tuple(values), query=None)


class StrictCursorCodec(LooseCursorCodec):
    """
    The default codec: a `LooseCursorCodec` whose cursors also contain the hash of
    the query, so a cursor is refused if the model, the filters or the order of the
    call are not those it was made for.

    It refuses the cursors without a hash, or a client could skip the check by
    removing it.

    Cursors are not secret, nor protected from changes: anyone can decode them.
    """

    uses_query_hash: ClassVar[bool] = True

    @classmethod
    def _to_content(cls, position: CursorPosition) -> dict[str, Any]:
        """
        :param position: the position of a row
        :return: what the cursor contains, with the hash of the query
        :raises InvalidConfigError: if the type of a value is not supported
        :raises ValueError: if the position has no hash of the query
        """
        if position.query is None:
            raise ValueError("The position has no hash of its query.")
        return {**super()._to_content(position), "q": position.query}

    @classmethod
    def _from_content(cls, content: Any) -> CursorPosition:
        """
        :param content: what a cursor contains, which can be any JSON value
        :return: the position, with the hash of the query
        :raises TypeError: or another error that `decode()` catches, if the content
            is wrong or has no hash
        """
        position = super()._from_content(content)
        if not isinstance(content["q"], str):
            raise TypeError("The hash of the query is not a string")
        return replace(position, query=content["q"])
