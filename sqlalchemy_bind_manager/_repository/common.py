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

from collections.abc import Iterable
from typing import Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import inspect
from sqlalchemy.orm import Mapper, class_mapper

from sqlalchemy_bind_manager.exceptions import UnmappedPropertyError

MODEL = TypeVar("MODEL")
PRIMARY_KEY = str | int | tuple | dict | UUID
ORDER_BY = Iterable[str | tuple[str, Literal["asc", "desc"]]]


def get_model_pk_names(model_class: type) -> list[str]:
    """Retrieves the primary key attributes from a SQLAlchemy model class.

    :param model_class: A SQLAlchemy model class
    :return: The names of the attributes, which can differ from the names of
        their columns
    """
    mapper: Mapper = inspect(model_class)  # type: ignore
    return [mapper.get_property_by_column(c).key for c in mapper.primary_key]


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


class CursorPageInfo(BaseModel):
    """Cursor-paginated query metadata."""

    items_per_page: int
    """The maximum number of items in a page."""
    total_items: int | None
    """The total items in all the pages, or None if they were not counted."""
    has_next_page: bool = False
    """True if there is a next page."""
    has_previous_page: bool = False
    """True if there is a previous page."""
    start_cursor: str | None = None
    """The cursor of the first item in the page, if the page has items."""
    end_cursor: str | None = None
    """The cursor of the last item in the page, if the page has items."""


class CursorPaginatedResult(BaseModel, Generic[MODEL]):
    """The result of a cursor paginated query."""

    items: list[MODEL]
    """The models returned by the query."""
    page_info: CursorPageInfo
    """The pagination metadata."""


def validate_mapped_property(model_class: type, property_name: str) -> None:
    """
    :param model_class: a mapped class
    :param property_name: the name of the property to check
    :raises UnmappedPropertyError: if it is not a mapped column of the model
    """
    if property_name not in class_mapper(model_class).column_attrs:
        raise UnmappedPropertyError(
            f"Property `{property_name}` is not mapped"
            f" in the ORM for model `{model_class}`"
        )
