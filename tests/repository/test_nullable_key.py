"""
Primary keys that contain a NULL. Only on SQLite, because PostgreSQL and MySQL refuse
them, except in models mapped to a view.
"""

import pytest
from sqlalchemy import insert
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Slot(Base):
    __tablename__ = "slots"
    row: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int | None] = mapped_column(primary_key=True, nullable=True)
    position: Mapped[int] = mapped_column(unique=True)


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
