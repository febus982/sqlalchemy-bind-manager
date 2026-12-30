"""Models with a composite key, where `get()` and `get_many()` are in test_load.py."""

import pytest

from sqlalchemy_bind_manager.repository import CursorReference

from .relationship_models import Seat


@pytest.fixture
def seats(store, repository_class):
    """A repository of 10 seats, 2 in each of the 5 rows."""
    return repository_class(bind=store, model_class=Seat)


def test_model_pk_refuses_composite_keys(seats):
    with pytest.raises(NotImplementedError, match="row, number"):
        seats._model_pk()


async def test_pages_without_a_cursor(seats, statements, sync_async_wrapper):
    with pytest.raises(NotImplementedError, match="on a unique column"):
        await sync_async_wrapper(seats.cursor_paginated_find(3))
    assert statements == []


async def test_pages_from_the_lowest_value(seats, sync_async_wrapper):
    """What the error suggests: every seat is read once, in order."""
    cursor, positions = CursorReference(column="position", value=0), []
    while cursor:
        page = await sync_async_wrapper(seats.cursor_paginated_find(3, cursor))
        assert page.page_info.has_previous_page == bool(positions)
        positions += [seat.position for seat in page.items]
        cursor = page.page_info.end_cursor if page.page_info.has_next_page else None
    assert positions == [11, 12, 21, 22, 31, 32, 41, 42, 51, 52]
