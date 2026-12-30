"""Models with a composite key, where `get()` and `get_many()` are in test_load.py."""

import pytest
from sqlalchemy import String, TypeDecorator, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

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


class LowerCase(TypeDecorator):
    """Converts the values with an SQL function."""

    impl = String
    cache_ok = True

    def bind_expression(self, bindvalue):
        return func.lower(bindvalue)


class Base(DeclarativeBase):
    pass


class Code(Base):
    __tablename__ = "codes"
    group: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(LowerCase, primary_key=True)


async def test_get_many_applies_the_sql_function_of_a_type(
    sa_bind, repository_class, sync_async_wrapper, sync_async_cm_wrapper
):
    """SQLAlchemy doesn't apply it to the values of a tuple."""
    async with sync_async_cm_wrapper(sa_bind.engine.begin()) as connection:
        if hasattr(connection, "run_sync"):
            await connection.run_sync(Base.metadata.create_all)
        else:
            Base.metadata.create_all(connection)
    codes = repository_class(bind=sa_bind, model_class=Code)
    models = [Code(group=n, code="ABC") for n in (1, 2, 3)]
    await sync_async_wrapper(codes.save_many(models))

    models = await sync_async_wrapper(codes.get_many([(1, "ABC"), (3, "ABC")]))
    assert sorted(model.group for model in models) == [1, 3]
