"""
Primary keys that contain a NULL. Only on SQLite, because PostgreSQL and MySQL refuse
them, except in models mapped to a view.
"""

from typing import ClassVar

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager.repository import CursorReference

from .relationship_models import Seat


class Base(DeclarativeBase):
    pass


class Slot(Base):
    __tablename__ = "slots"
    row: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int | None] = mapped_column(primary_key=True, nullable=True)
    position: Mapped[int] = mapped_column(unique=True)


slot_view = select(
    Slot.row.label("row"),
    func.coalesce(Slot.number, 0).label("number"),
    Slot.position.label("position"),
).subquery()


class SlotView(Base):
    """Its key has an SQL expression, which doesn't tell if it can be NULL."""

    __table__ = slot_view
    __mapper_args__: ClassVar = {"primary_key": [slot_view.c.row, slot_view.c.number]}


@pytest.fixture
async def slots(sa_bind, repository_class, sync_async_wrapper, sync_async_cm_wrapper):
    """A repository of 4 slots. Those at the positions 2 and 4 have no number."""
    keys = [(1, 1), (1, None), (2, 1), (2, None)]
    rows = [
        {"row": row, "number": number, "position": position}
        for position, (row, number) in enumerate(keys, start=1)
    ]
    async with sync_async_cm_wrapper(sa_bind.engine.begin()) as connection:
        if hasattr(connection, "run_sync"):
            await connection.run_sync(Base.metadata.create_all)
        else:
            Base.metadata.create_all(connection)
        await sync_async_wrapper(connection.execute(insert(Slot.__table__), rows))
    return repository_class(bind=sa_bind, model_class=Slot)


@pytest.mark.parametrize(
    ("identifiers", "positions"),
    [
        ([(1, None)], [2]),
        ([(1, None), {"row": 2, "number": None}], [2, 4]),
        ([(1, 1), (1, None), (2, 1)], [1, 2, 3]),
    ],
)
async def test_get_many(slots, sync_async_wrapper, identifiers, positions):
    models = await sync_async_wrapper(slots.get_many(identifiers))
    assert sorted(slot.position for slot in models) == positions


@pytest.mark.parametrize(
    ("value", "is_before_cursor", "positions"),
    [(0, False, [1, 2]), (1, False, [2, 3]), (4, True, [2, 3])],
)
async def test_cursor_pages(
    slots, sync_async_wrapper, value, is_before_cursor, positions
):
    cursor = CursorReference(column="position", value=value)
    page = await sync_async_wrapper(
        slots.cursor_paginated_find(2, cursor, is_before_cursor)
    )
    assert [slot.position for slot in page.items] == positions
    assert page.page_info.has_next_page
    assert page.page_info.has_previous_page == (value != 0)


@pytest.mark.parametrize(("model_class", "count"), [(Slot, 1), (Seat, 0)])
def test_only_nullable_columns_change_the_join(
    repository_class, sa_bind, model_class, count
):
    repo = repository_class(bind=sa_bind, model_class=model_class)
    cursor = CursorReference(column="position", value=0)
    query = str(repo._cursor_paginated_query(select(model_class), cursor))
    assert query.count("IS NOT DISTINCT FROM") == count


async def test_cursor_pages_of_a_key_with_an_expression(
    slots, sa_bind, repository_class, sync_async_wrapper
):
    views = repository_class(bind=sa_bind, model_class=SlotView)
    cursor = CursorReference(column="position", value=0)
    page = await sync_async_wrapper(views.cursor_paginated_find(2, cursor))
    assert [view.position for view in page.items] == [1, 2]
