"""Models with a composite key, where `get()` and `get_many()` are in test_load.py."""

import pytest
from sqlalchemy import String, TypeDecorator, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .cursor_helpers import read_pages
from .relationship_models import Seat


@pytest.fixture
def seats(store, repository_class):
    """A repository of 10 seats, 2 in each of the 5 rows."""
    return repository_class(bind=store, model_class=Seat)


def test_model_pk_refuses_composite_keys(seats):
    with pytest.raises(NotImplementedError, match="row, number"):
        seats._model_pk()


async def test_every_page(seats, sync_async_wrapper):
    """Without `order_by`, the order is the whole key."""
    models = await read_pages(sync_async_wrapper, seats, 3)
    positions = [seat.position for seat in models]
    assert positions == [11, 12, 21, 22, 31, 32, 41, 42, 51, 52]


async def test_pages_ordered_by_a_part_of_the_key(seats, sync_async_wrapper):
    order_by = [("number", "desc")]
    models = await read_pages(sync_async_wrapper, seats, 3, order_by=order_by)
    positions = [seat.position for seat in models]
    assert positions == [52, 42, 32, 22, 12, 51, 41, 31, 21, 11]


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
