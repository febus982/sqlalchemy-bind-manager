"""
Typing cases for repository slots, checked by `mypy --strict` (see tox.ini).
Not collected by pytest: nothing here runs.
"""

from typing import Protocol, assert_type

from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import SQLAlchemyBindManager
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager.uow import (
    AsyncUnitOfWork,
    RepositorySlot,
    UnitOfWork,
    async_repository,
    repository,
)


class Base(DeclarativeBase):
    pass


class BookModel(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)


class OrderModel(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)


class OrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel


class ClockOrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel

    def __init__(self, *, uow: AsyncUnitOfWork, clock: int) -> None:
        super().__init__(uow=uow)
        self.clock = clock


def build_orders(uow: AsyncUnitOfWork) -> ClockOrderRepository:
    return ClockOrderRepository(uow=uow, clock=1)


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)
    orders = async_repository(OrderRepository)
    factory_orders = RepositorySlot(build_orders, is_async=True)
    # mypy older than 2.0 reports a false arg-type error without the annotation
    annotated_orders: RepositorySlot[ClockOrderRepository] = RepositorySlot(
        lambda uow: ClockOrderRepository(uow=uow, clock=1), is_async=True
    )
    lambda_orders = RepositorySlot(
        lambda uow: ClockOrderRepository(uow=uow, clock=1), is_async=True
    )


class SyncBookRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel


class SyncClockOrderRepository(SQLAlchemyRepository[OrderModel]):
    _model = OrderModel

    def __init__(self, *, uow: UnitOfWork, clock: int) -> None:
        super().__init__(uow=uow)
        self.clock = clock


def build_sync_orders(uow: UnitOfWork) -> SyncClockOrderRepository:
    return SyncClockOrderRepository(uow=uow, clock=1)


class SyncUnitOfWork(UnitOfWork):
    books = repository(BookModel)
    custom_books = repository(SyncBookRepository)
    factory_orders = RepositorySlot(build_sync_orders, is_async=False)
    lambda_orders = RepositorySlot(
        lambda uow: SyncClockOrderRepository(uow=uow, clock=1), is_async=False
    )


class HasBooks(Protocol):
    @property
    def books(self) -> SQLAlchemyAsyncRepository[BookModel]: ...


def needs_books(uow: HasBooks) -> None: ...


def make_uow(manager: SQLAlchemyBindManager) -> None:
    assert_type(AppUnitOfWork([manager.get_async_bind()]), AppUnitOfWork)


async def check_async(uow: AppUnitOfWork) -> None:
    async with uow.transaction() as active_uow:
        assert_type(active_uow, AppUnitOfWork)
        assert_type(active_uow.books, SQLAlchemyAsyncRepository[BookModel])
        assert_type(await active_uow.books.get(1), BookModel)
        assert_type(active_uow.orders, OrderRepository)
        assert_type(active_uow.factory_orders, ClockOrderRepository)
        assert_type(active_uow.annotated_orders, ClockOrderRepository)
        assert_type(active_uow.lambda_orders, ClockOrderRepository)
        needs_books(active_uow)
    assert_type(
        AppUnitOfWork.books, RepositorySlot[SQLAlchemyAsyncRepository[BookModel]]
    )


def check_sync(uow: SyncUnitOfWork) -> None:
    with uow.transaction() as active_uow:
        assert_type(active_uow, SyncUnitOfWork)
        assert_type(active_uow.books, SQLAlchemyRepository[BookModel])
        assert_type(active_uow.books.get(1), BookModel)
        assert_type(active_uow.custom_books, SyncBookRepository)
        assert_type(active_uow.factory_orders, SyncClockOrderRepository)
        assert_type(active_uow.lambda_orders, SyncClockOrderRepository)
