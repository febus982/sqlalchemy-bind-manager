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

from typing import Generic, TypeVar
from uuid import UUID

from pydantic import BaseModel, StrictInt, StrictStr
from sqlalchemy import inspect
from sqlalchemy.orm import Mapper

MODEL = TypeVar("MODEL")
PRIMARY_KEY = str | int | tuple | dict | UUID

# Constrained rather than bound: a bound TypeVar would happily bind to the
# union of the constraints, which lets mismatched operands (e.g. `str >= UUID`)
# pass unnoticed. Constraining makes the checker solve for one concrete type,
# so a cursor value and the reference it is compared against are provably the
# same type.
CURSOR_VALUE = TypeVar("CURSOR_VALUE", StrictStr, StrictInt, UUID)


def get_model_pk_names(model_class: type) -> list[str]:
    """Retrieves the primary key attributes from a SQLAlchemy model class.

    :param model_class: A SQLAlchemy model class
    :return: The names of the attributes, which can differ from the names of
        their columns
    """
    mapper: Mapper = inspect(model_class)  # type: ignore
    return [mapper.get_property_by_column(c).key for c in mapper.primary_key]


def get_model_pk_name(model_class: type) -> str:
    """Retrieves the primary key attribute from a SQLAlchemy model class.

    :param model_class: A SQLAlchemy model class
    :return: The name of the attribute, which can differ from the name of its
        column
    :raises NotImplementedError: If the model has composite primary keys
    """
    names = get_model_pk_names(model_class)
    if len(names) > 1:
        raise NotImplementedError("Composite primary keys are not supported.")
    return names[0]


class PageInfo(BaseModel):
    """Paginated query metadata."""

    page: int
    """The current page number."""
    items_per_page: int
    """The maximum number of items in a page."""
    total_pages: int
    """The number of available pages."""
    total_items: int
    """The total items in all the pages."""
    has_next_page: bool
    """True if there is a next page."""
    has_previous_page: bool
    """True if there is a previous page."""


class PaginatedResult(BaseModel, Generic[MODEL]):
    """The result of a paginated query."""

    items: list[MODEL]
    """The models returned by the query."""
    page_info: PageInfo
    """The pagination metadata."""


class CursorReference(BaseModel, Generic[CURSOR_VALUE]):
    """A cursor position: an ordering column and a threshold value.

    Generic in the value type so a cursor value read from a model and the
    reference it is compared against are known to be the same type. The
    parameter can be omitted (`CursorReference(column="id", value=123)`);
    it is inferred, and existing annotations that name the class bare keep
    working.
    """

    column: str
    value: CURSOR_VALUE


class CursorPageInfo(BaseModel):
    """Cursor-paginated query metadata."""

    items_per_page: int
    """The maximum number of items in a page."""
    total_items: int
    """The total items in all the pages."""
    has_next_page: bool = False
    """True if there is a next page."""
    has_previous_page: bool = False
    """True if there is a previous page."""
    start_cursor: CursorReference | None = None
    """The cursor of the first item in the page, if the page has items."""
    end_cursor: CursorReference | None = None
    """The cursor of the last item in the page, if the page has items."""


class CursorPaginatedResult(BaseModel, Generic[MODEL]):
    """The result of a cursor paginated query."""

    items: list[MODEL]
    """The models returned by the query."""
    page_info: CursorPageInfo
    """The pagination metadata."""
