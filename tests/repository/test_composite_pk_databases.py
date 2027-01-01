"""The queries of models with a composite key, on every database engine."""

import pytest
from sqlalchemy import select

from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)

from .cursor_helpers import cursor_at
from .relationship_models import Seat, is_loaded, make_books, make_seats


@pytest.fixture
async def seats(server_bind, sync_async_wrapper):
    """A repository of 10 seats, 2 in each of the 5 rows."""
    is_async = hasattr(server_bind.engine, "sync_engine")
    repository = SQLAlchemyAsyncRepository if is_async else SQLAlchemyRepository
    seats = repository(bind=server_bind, model_class=Seat)
    models = [seat for book in make_books() for seat in make_seats(book)]
    await sync_async_wrapper(seats.save_many(models))
    return seats


@pytest.mark.parametrize("load", [None, ["book"]])
async def test_composite_keys_on_every_database(seats, sync_async_wrapper, load):
    call = sync_async_wrapper

    def check(models, positions) -> None:
        assert [seat.position for seat in models] == positions
        assert all(is_loaded(seat, "book") == bool(load) for seat in models)

    keys = [(1, 2), {"row": 3, "number": 1}, (9, 9)]
    models = await call(seats.get_many(keys, load=load))
    check(sorted(models, key=lambda seat: seat.position), [12, 31])

    page = await call(seats.cursor_paginated_find(items_per_page=3, load=load))
    check(page.items, [11, 12, 21])

    cursor = cursor_at(seats, 3, 1)
    page = await call(
        seats.cursor_paginated_find(
            items_per_page=3, cursor=cursor, find_before_cursor=True, load=load
        )
    )
    check(page.items, [12, 21, 22])


async def test_null_safe_comparison_on_every_database(
    seats, sync_async_wrapper, sync_async_cm_wrapper
):
    """Cursor pages use it for nullable key columns, which only SQLite allows here."""
    stmt = select(Seat.row).where(Seat.row.is_not_distinct_from(Seat.row))
    async with sync_async_cm_wrapper(seats._use_session()) as session:
        result = await sync_async_wrapper(session.execute(stmt))
        assert len(result.all()) == 10
