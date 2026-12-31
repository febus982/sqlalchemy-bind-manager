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

from collections.abc import Callable, Sequence
from math import ceil
from typing import Any

from .common import (
    MODEL,
    CursorPageInfo,
    CursorPaginatedResult,
    PageInfo,
    PaginatedResult,
)


class CursorPaginatedResultPresenter:
    @staticmethod
    def build_result(
        rows: Sequence[tuple[MODEL, bool, tuple[Any, ...]]],
        total_items_count: int | None,
        items_per_page: int,
        find_before_cursor: bool,
        encode_cursor: Callable[[tuple[Any, ...]], str],
    ) -> CursorPaginatedResult[MODEL]:
        """
        Produces a structured paginated result identifying previous/next pages
        and slicing results accordingly.

        :param rows: the models, in order, each with True if it is on the other
            side of the cursor, so not in the page, and the values of its position.
            There can be a model more than the page needs, which tells that there
            is another page
        :param total_items_count: the number of models in all the pages, or None if
            they were not counted
        :param items_per_page: the maximum number of models in the page
        :param find_before_cursor: True if the page is before a cursor
        :param encode_cursor: returns the cursor of a position
        :return: the page
        """
        items = [(model, values) for model, is_other, values in rows if not is_other]
        has_other_side = len(items) < len(rows)
        has_more = len(items) > items_per_page
        if find_before_cursor:
            # Not `items[-items_per_page:]`, which is every item if it is 0
            items = items[max(len(items) - items_per_page, 0) :]
            has_previous_page, has_next_page = has_more, has_other_side
        else:
            items = items[:items_per_page]
            has_previous_page, has_next_page = has_other_side, has_more

        return CursorPaginatedResult(
            items=[model for model, _ in items],
            page_info=CursorPageInfo(
                items_per_page=items_per_page,
                total_items=total_items_count,
                has_previous_page=has_previous_page,
                has_next_page=has_next_page,
                start_cursor=encode_cursor(items[0][1]) if items else None,
                end_cursor=encode_cursor(items[-1][1]) if items else None,
            ),
        )


class PaginatedResultPresenter:
    @staticmethod
    def build_result(
        result_items: list[MODEL],
        total_items_count: int,
        page: int,
        items_per_page: int,
    ) -> PaginatedResult:
        total_pages = (
            0
            if total_items_count == 0 or total_items_count is None
            else ceil(total_items_count / items_per_page)
        )

        _page = 0 if len(result_items) == 0 else min(page, total_pages)
        has_next_page = bool(_page and _page < total_pages)
        has_previous_page = bool(_page and _page > 1)

        return PaginatedResult(
            items=result_items,
            page_info=PageInfo(
                page=_page,
                items_per_page=items_per_page,
                total_items=total_items_count,
                total_pages=total_pages,
                has_next_page=has_next_page,
                has_previous_page=has_previous_page,
            ),
        )
