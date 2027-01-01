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

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Context, Decimal
from enum import Enum
from typing import Any, Literal

from sqlalchemy_bind_manager.exceptions import InvalidConfigError

from .codecs import to_text

Order = tuple[tuple[str, Literal["asc", "desc"]], ...]


def query_hash(
    model_class: type, search_params: Mapping[str, Any] | None, order: Order
) -> str:
    """
    Identifies the query of a cursor, so that using the cursor in another one can
    be refused. It is the same in every process, and hides the names of the model
    and its columns, but it is not a signature.

    :param model_class: the model, identified by its name without the module
    :param search_params: the filters. The value of a filter of an unknown type
        is left out, because a text that changes between processes would refuse
        valid cursors
    :param order: every ordering column, with its direction
    :return: the hash, 32 hexadecimal characters
    """
    filters = sorted(
        [name, *_filter_text(value)] for name, value in (search_params or {}).items()
    )
    content = json.dumps([model_class.__name__, filters, order], separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()[:32]


def _filter_text(value: object) -> tuple[str, ...]:
    """
    :param value: the value of a filter
    :return: its kind and text, the same for equal values, or nothing if its type
        is unknown
    """
    if isinstance(value, Enum):
        # Combinations of flags can have no name
        name = value.name
        return ("enum", type(value).__name__, name) if name else ()
    if isinstance(value, float):
        return "float", repr(value)
    if isinstance(value, datetime) and value.tzinfo:
        try:
            value = value.astimezone(UTC)
        except OverflowError:
            pass  # Too close to the first or last date to have a time in UTC
    elif isinstance(value, Decimal) and value.is_finite():
        # As precise as the value, or it would be rounded
        value = value.normalize(Context(prec=len(value.as_tuple().digits)))
    try:
        return to_text(value)
    except InvalidConfigError:
        return ()  # A filter can have any type, also those cursors can't contain
