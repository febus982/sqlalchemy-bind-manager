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


class CustomAsyncOrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel

    def __init__(self, *, uow: AsyncUnitOfWork | None = None, clock: int = 0) -> None:
        super().__init__(uow=uow)
        self.clock = clock


def build_async_orders(uow: AsyncUnitOfWork) -> CustomAsyncOrderRepository:
    return CustomAsyncOrderRepository(uow=uow, clock=1)


class AppUnitOfWork(AsyncUnitOfWork):
    books = async_repository(BookModel)
    orders = async_repository(OrderRepository)
    custom_orders = RepositorySlot(build_async_orders, is_async=True)
    annotated_orders: RepositorySlot[CustomAsyncOrderRepository] = RepositorySlot(
        lambda uow: CustomAsyncOrderRepository(uow=uow, clock=1),
        is_async=True,
    )


class SyncBookRepository(SQLAlchemyRepository[BookModel]):
    _model = BookModel


class CustomSyncOrderRepository(SQLAlchemyRepository[OrderModel]):
    _model = OrderModel

    def __init__(self, *, uow: UnitOfWork | None = None, clock: int = 0) -> None:
        super().__init__(uow=uow)
        self.clock = clock


def build_sync_orders(uow: UnitOfWork) -> CustomSyncOrderRepository:
    return CustomSyncOrderRepository(uow=uow, clock=1)


class SyncUnitOfWork(UnitOfWork):
    books = repository(BookModel)
    custom_books = repository(SyncBookRepository)
    named_orders = RepositorySlot(build_sync_orders, is_async=False)
    lambda_orders = RepositorySlot(
        lambda uow: CustomSyncOrderRepository(uow=uow, clock=1),
        is_async=False,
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
        assert_type(active_uow.custom_orders, CustomAsyncOrderRepository)
        assert_type(active_uow.annotated_orders, CustomAsyncOrderRepository)
        needs_books(active_uow)
    assert_type(
        AppUnitOfWork.books, RepositorySlot[SQLAlchemyAsyncRepository[BookModel]]
    )
    assert_type(AppUnitOfWork.custom_orders, RepositorySlot[CustomAsyncOrderRepository])


def check_sync(uow: SyncUnitOfWork) -> None:
    with uow.transaction() as active_uow:
        assert_type(active_uow, SyncUnitOfWork)
        assert_type(active_uow.books, SQLAlchemyRepository[BookModel])
        assert_type(active_uow.books.get(1), BookModel)
        assert_type(active_uow.custom_books, SyncBookRepository)
        assert_type(active_uow.named_orders, CustomSyncOrderRepository)
        assert_type(active_uow.lambda_orders, CustomSyncOrderRepository)
    assert_type(SyncUnitOfWork.named_orders, RepositorySlot[CustomSyncOrderRepository])
    assert_type(SyncUnitOfWork.lambda_orders, RepositorySlot[CustomSyncOrderRepository])
