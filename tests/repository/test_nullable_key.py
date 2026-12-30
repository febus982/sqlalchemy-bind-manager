"""
Primary keys that contain a NULL. Only on SQLite, because PostgreSQL and MySQL refuse
them in a table: there they come from views and outer joins.
"""

from typing import ClassVar

import pytest
from sqlalchemy import Column, ForeignKey, Integer, Table, func, insert, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager._repository.base_repository import preserves_not_null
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


racks = Table("racks", Base.metadata, Column("rack_id", Integer, primary_key=True))
boxes = Table(
    "boxes",
    Base.metadata,
    Column("box_id", Integer, primary_key=True),
    Column("box_rack_id", ForeignKey("racks.rack_id")),
)
racks_and_boxes = racks.outerjoin(boxes)
rack_query = select(racks, boxes).select_from(racks_and_boxes)


class JoinedRack(Base):
    """Mapped to an outer join: `box_id` is NULL, from a column that can't be."""

    __table__ = racks_and_boxes
    __mapper_args__: ClassVar = {"primary_key": [racks.c.rack_id, boxes.c.box_id]}


class QueriedRack(Base):
    """The same, mapped to a query."""

    __table__ = rack_query.subquery("queried_racks")
    __mapper_args__: ClassVar = {
        "primary_key": [__table__.c.rack_id, __table__.c.box_id]
    }


class RackByBox(Base):
    """The whole key can be NULL, and SQLAlchemy has no model for these rows."""

    __table__ = rack_query.subquery("racks_by_box")
    __mapper_args__: ClassVar = {
        "primary_key": [__table__.c.box_id, __table__.c.box_rack_id]
    }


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
        # The rack 2 has no box
        rack_rows = [{"rack_id": n} for n in (1, 2, 3, 4)]
        await sync_async_wrapper(connection.execute(insert(racks), rack_rows))
        box_rows = [{"box_id": n * 10, "box_rack_id": n} for n in (1, 3, 4)]
        await sync_async_wrapper(connection.execute(insert(boxes), box_rows))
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


@pytest.mark.parametrize(
    ("model_class", "racks"),
    [(JoinedRack, [1, 2, 3, 4]), (QueriedRack, [1, 2, 3, 4]), (RackByBox, [1, 3, 4])],
)
async def test_cursor_pages_of_an_outer_join(
    slots, sa_bind, repository_class, sync_async_wrapper, model_class, racks
):
    """A row lost from a page would also look like the end of the results."""
    repo = repository_class(bind=sa_bind, model_class=model_class)
    cursor, found = CursorReference(column="rack_id", value=0), []
    while cursor:
        page = await sync_async_wrapper(repo.cursor_paginated_find(1, cursor))
        found += [rack.rack_id for rack in page.items]
        cursor = page.page_info.end_cursor if page.page_info.has_next_page else None
    assert found == racks


async def test_get_many_skips_an_empty_key(
    slots, sa_bind, repository_class, sync_async_wrapper
):
    repo = repository_class(bind=sa_bind, model_class=RackByBox)
    models = await sync_async_wrapper(repo.get_many([(None, None), (10, 1)]))
    assert [model and model.rack_id for model in models] == [1]


def test_only_tables_and_inner_joins_keep_columns_not_null():
    assert preserves_not_null(racks)
    assert preserves_not_null(racks.join(boxes))
    assert not preserves_not_null(racks.join(boxes, isouter=True))
    assert not preserves_not_null(racks.join(boxes, full=True))
    assert not preserves_not_null(rack_query.subquery())
