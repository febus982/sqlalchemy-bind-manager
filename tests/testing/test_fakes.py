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

"""Tests of the fake units of work, which run with no database."""

import inspect
import subprocess
import sys

import pytest
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from sqlalchemy_bind_manager import testing
from sqlalchemy_bind_manager.exceptions import (
    AfterCommitHookError,
    NoActiveTransactionError,
    ReadOnlyTransactionError,
    TransactionAlreadyActiveError,
)
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from sqlalchemy_bind_manager.testing import (
    FakeUnitOfWork,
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
    book_id: Mapped[int] = mapped_column(primary_key=True)


class OrderModel(Base):
    __tablename__ = "orders"
    order_id: Mapped[int] = mapped_column(primary_key=True)


class OrderRepository(SQLAlchemyRepository[OrderModel]):
    _model = OrderModel

    def find_open(self, customer_id: int) -> list[OrderModel]:
        raise AssertionError("the fake must not run repository code")


class AsyncOrderRepository(SQLAlchemyAsyncRepository[OrderModel]):
    _model = OrderModel

    async def find_open(self, customer_id: int) -> list[OrderModel]:
        raise AssertionError("the fake must not run repository code")


class SyncApp(UnitOfWork):
    books = repository(BookModel)
    orders = repository(OrderRepository)
    custom = RepositorySlot(lambda uow: OrderRepository(uow=uow), is_async=False)

    def __init__(self, binds, clock) -> None:
        super().__init__(binds)
        self.clock = clock


class AsyncApp(AsyncUnitOfWork):
    books = async_repository(BookModel)
    orders = async_repository(AsyncOrderRepository)
    custom = RepositorySlot(lambda uow: AsyncOrderRepository(uow=uow), is_async=True)

    def __init__(self, binds, clock) -> None:
        super().__init__(binds)
        self.clock = clock


@pytest.fixture(params=["sync", "async"])
def is_async(request) -> bool:
    return request.param == "async"


@pytest.fixture
def app_class(is_async):
    return AsyncApp if is_async else SyncApp


@pytest.fixture
def make_fake(app_class):
    """Builds a fake of the app class, with a stand-in for the custom slot."""

    def make(**stand_ins):
        stand_ins.setdefault("custom", object())
        return FakeUnitOfWork(app_class, **stand_ins)

    return make


@pytest.fixture
def as_hook(is_async):
    """Turns a function into a hook of the right kind."""

    def wrap(function):
        if not is_async:
            return function

        async def hook():
            function()

        return hook

    return wrap


@pytest.fixture
def transaction(sync_async_cm_wrapper):
    def open_transaction(uow, **options):
        return sync_async_cm_wrapper(uow.transaction(**options))

    return open_transaction


@pytest.fixture
def savepoint(sync_async_cm_wrapper):
    def open_savepoint(active_uow):
        return sync_async_cm_wrapper(active_uow.savepoint())

    return open_savepoint


# The faked object


def test_uow_is_an_object_of_the_faked_class(make_fake, app_class):
    fake = make_fake()

    assert isinstance(fake.uow, app_class)
    assert type(fake.uow).__name__ == f"Fake{app_class.__name__}"


def test_faked_init_is_not_called(make_fake):
    # The app classes require a clock, which is never given
    assert not hasattr(make_fake().uow, "clock")


def test_each_fake_has_its_own_class_and_stand_ins(make_fake):
    first, second = make_fake(), make_fake()

    assert type(first.uow) is not type(second.uow)
    assert first.repos.books is not second.repos.books


@pytest.mark.parametrize("wrong", [object, BookModel, OrderRepository, "AsyncApp"])
def test_non_unit_of_work_raises(wrong):
    with pytest.raises(TypeError, match="FakeUnitOfWork requires"):
        FakeUnitOfWork(wrong)


# Automatic mocks


async def test_model_slot_is_mocked_from_the_generic_repository(
    make_fake, is_async, transaction
):
    fake = make_fake()
    generic = SQLAlchemyAsyncRepository if is_async else SQLAlchemyRepository

    async with transaction(fake.uow) as active_uow:
        assert active_uow.books is fake.repos.books
    assert isinstance(fake.repos.books, generic)


async def test_repository_slot_is_mocked_from_its_class(
    make_fake, is_async, transaction, sync_async_wrapper
):
    fake = make_fake()
    orders = [OrderModel(order_id=1)]
    fake.repos.orders.find_open.return_value = orders

    async with transaction(fake.uow) as active_uow:
        found = await sync_async_wrapper(active_uow.orders.find_open(3))

    assert found is orders
    assert isinstance(
        fake.repos.orders, AsyncOrderRepository if is_async else OrderRepository
    )
    fake.repos.orders.find_open.assert_called_once_with(3)


async def test_async_methods_are_awaitable(transaction):
    fake = FakeUnitOfWork(AsyncApp, custom=object())
    fake.repos.books.get.return_value = BookModel(book_id=1)

    async with transaction(fake.uow) as active_uow:
        book = await active_uow.books.get(1)

    assert book.book_id == 1
    fake.repos.books.get.assert_awaited_once_with(1)


def test_misspelled_method_raises(make_fake):
    with pytest.raises(AttributeError):
        make_fake().repos.orders.find_opne


def test_cursor_pages_have_the_signature_of_the_repository(make_fake):
    signature = inspect.signature(make_fake().repos.books.cursor_paginated_find)
    signature.bind(None, ["id"], 2, "cursor", find_before_cursor=True)
    with pytest.raises(TypeError):
        signature.bind(items_per_page=2, is_before_cursor=True)


def test_wrong_signature_raises(make_fake):
    with pytest.raises(TypeError):
        make_fake().repos.orders.find_open(3, 4)


async def test_return_values_are_left_to_the_test(make_fake, sync_async_wrapper):
    repo = make_fake().repos.books
    book = BookModel(book_id=1)

    # No default: a database could change what save() returns
    assert await sync_async_wrapper(repo.save(book)) is not book

    saved = BookModel(book_id=2)
    repo.save.return_value = saved
    assert await sync_async_wrapper(repo.save(book)) is saved


# Stand-ins


async def test_streams_yield_the_given_lists(make_fake, transaction, is_async):
    fake = make_fake()
    books = [BookModel(book_id=1)]
    stream_find = fake.repos.books.stream_find
    async with transaction(fake.uow) as active_uow:
        if is_async:
            stream_find.return_value.__aiter__.return_value = [books]
            stream = active_uow.books.stream_find(batch_size=10)
            assert [batch async for batch in stream] == [books]
        else:
            stream_find.return_value = [books]
            assert list(active_uow.books.stream_find(batch_size=10)) == [books]
    stream_find.assert_called_once_with(batch_size=10)


async def test_stand_in_replaces_the_mock(make_fake, transaction):
    books = object()
    fake = make_fake(books=books)

    async with transaction(fake.uow) as active_uow:
        assert active_uow.books is books
    assert fake.repos.books is books


async def test_stand_ins_are_shared_by_transactions(make_fake, transaction):
    fake = make_fake()

    async with transaction(fake.uow) as first:
        first_orders = first.orders
    async with transaction(fake.uow) as second:
        assert second.orders is first_orders


async def test_custom_factory_without_stand_in_raises_when_used(app_class, transaction):
    fake = FakeUnitOfWork(app_class)

    with pytest.raises(ValueError, match="custom factory"):
        fake.repos.custom
    async with transaction(fake.uow) as active_uow:
        assert active_uow.books is fake.repos.books
        with pytest.raises(ValueError, match=r"FakeUnitOfWork\("):
            active_uow.custom


async def test_custom_factory_uses_its_stand_in(make_fake, transaction):
    custom = object()
    fake = make_fake(custom=custom)

    async with transaction(fake.uow) as active_uow:
        assert active_uow.custom is custom


def test_unknown_stand_in_raises(make_fake):
    with pytest.raises(ValueError, match=r"'boks'.*books, custom, orders"):
        make_fake(boks=object())


def test_unknown_repo_raises(make_fake):
    repos = make_fake().repos
    with pytest.raises(AttributeError, match=r"'boks'.*books, custom, orders"):
        repos.boks
    assert not hasattr(repos, "boks")


def test_repos_lists_the_slots(make_fake):
    assert dir(make_fake().repos) == ["books", "custom", "orders"]


def test_repos_are_read_only(make_fake):
    repos = make_fake().repos
    with pytest.raises(AttributeError, match=r"books=\.\.\."):
        repos.books = object()


def test_repos_keeps_dunders(make_fake):
    repos = make_fake().repos
    assert "_Repositories" in repr(repos)
    assert repos.__class__.__name__ == "_Repositories"


def test_slot_named_like_a_private_attribute(is_async):
    slot = async_repository if is_async else repository

    class App(AsyncUnitOfWork if is_async else UnitOfWork):
        _fake = slot(BookModel)
        _stand_in = slot(OrderModel)

    fake = FakeUnitOfWork(App)
    assert isinstance(
        fake.repos._fake,
        SQLAlchemyAsyncRepository if is_async else SQLAlchemyRepository,
    )
    assert fake.repos._fake is not fake.repos._stand_in


def test_class_without_slots(is_async):
    fake = FakeUnitOfWork(AsyncUnitOfWork if is_async else UnitOfWork)

    with pytest.raises(AttributeError, match="Its slots: none"):
        fake.repos.books


async def test_inherited_and_redeclared_slots(is_async, transaction):
    slot = async_repository if is_async else repository
    parent = AsyncApp if is_async else SyncApp

    class Child(parent):
        books = slot(OrderModel)

    fake = FakeUnitOfWork(Child, custom=object())

    async with transaction(fake.uow) as active_uow:
        assert active_uow.orders is fake.repos.orders
    assert fake.repos.books is not None


def test_stand_in_for_a_slot_named_like_the_class_parameter(is_async):
    slot = async_repository if is_async else repository

    class App(AsyncUnitOfWork if is_async else UnitOfWork):
        uow_class = slot(BookModel)

    stand_in = object()
    assert FakeUnitOfWork(App, uow_class=stand_in).repos.uow_class is stand_in


# Real transaction code


async def test_clean_exit_commits(make_fake, transaction):
    fake = make_fake()

    async with transaction(fake.uow):
        pass

    assert (fake.commits, fake.rollbacks) == (1, 0)


async def test_failing_block_rolls_back(make_fake, transaction):
    fake = make_fake()

    with pytest.raises(ZeroDivisionError):
        async with transaction(fake.uow):
            1 / 0

    assert (fake.commits, fake.rollbacks) == (0, 1)


async def test_read_only_exit_rolls_back(make_fake, transaction):
    fake = make_fake()

    async with transaction(fake.uow, read_only=True):
        pass

    assert (fake.commits, fake.rollbacks) == (0, 1)


async def test_counts_accumulate(make_fake, transaction):
    fake = make_fake()

    for _ in range(2):
        async with transaction(fake.uow):
            pass
    async with transaction(fake.uow, read_only=True):
        pass

    assert (fake.commits, fake.rollbacks) == (2, 1)


async def test_hooks_run_after_commit(make_fake, transaction, as_hook):
    fake = make_fake()
    calls = []

    async with transaction(fake.uow) as active_uow:
        active_uow.after_commit(as_hook(lambda: calls.append(fake.commits)))
        assert calls == []

    assert calls == [1]


async def test_async_fake_runs_sync_and_async_hooks():
    fake = FakeUnitOfWork(AsyncApp, custom=object())
    calls = []

    def sync_hook() -> None:
        calls.append(("sync", fake.commits))

    async def async_hook() -> None:
        calls.append(("async", fake.commits))

    async with fake.uow.transaction() as active_uow:
        active_uow.after_commit(sync_hook)
        active_uow.after_commit(async_hook)
        assert calls == []

    assert calls == [("sync", 1), ("async", 1)]


async def test_hooks_do_not_run_on_failure(make_fake, transaction, as_hook):
    fake = make_fake()
    calls = []

    with pytest.raises(ZeroDivisionError):
        async with transaction(fake.uow) as active_uow:
            active_uow.after_commit(as_hook(lambda: calls.append(1)))
            1 / 0

    assert calls == []


async def test_failing_hook_raises(make_fake, transaction, as_hook):
    fake = make_fake()

    with pytest.raises(AfterCommitHookError):
        async with transaction(fake.uow) as active_uow:
            active_uow.after_commit(as_hook(lambda: 1 / 0))

    assert fake.commits == 1


async def test_hooks_are_refused_in_read_only(make_fake, transaction, as_hook):
    fake = make_fake()

    async with transaction(fake.uow, read_only=True) as active_uow:
        with pytest.raises(ReadOnlyTransactionError):
            active_uow.after_commit(as_hook(lambda: None))


async def test_failed_savepoint_discards_its_hooks(
    make_fake, transaction, savepoint, as_hook
):
    fake = make_fake()
    calls = []

    async with transaction(fake.uow) as active_uow:
        active_uow.after_commit(as_hook(lambda: calls.append("outer")))
        with pytest.raises(ZeroDivisionError):
            async with savepoint(active_uow):
                active_uow.after_commit(as_hook(lambda: calls.append("inner")))
                1 / 0
        async with savepoint(active_uow):
            active_uow.after_commit(as_hook(lambda: calls.append("kept")))

    assert calls == ["outer", "kept"]
    assert fake.commits == 1


async def test_nesting_is_refused(make_fake, transaction):
    fake = make_fake()

    async with transaction(fake.uow):
        with pytest.raises(TransactionAlreadyActiveError):
            async with transaction(fake.uow):
                pass


async def test_inactive_uow_raises(make_fake, transaction, as_hook):
    fake = make_fake()

    with pytest.raises(NoActiveTransactionError):
        fake.uow.books
    async with transaction(fake.uow) as active_uow:
        pass
    with pytest.raises(NoActiveTransactionError):
        active_uow.orders
    with pytest.raises(NoActiveTransactionError):
        active_uow.after_commit(as_hook(lambda: None))


async def test_use_session_raises(make_fake, transaction):
    fake = make_fake()

    with pytest.raises(NoActiveTransactionError):
        fake.uow.use_session()
    async with transaction(fake.uow) as active_uow:
        with pytest.raises(NotImplementedError, match="test database"):
            active_uow.use_session()

    # The block was not broken by the error
    assert fake.commits == 1


# Packaging


def test_exports():
    assert testing.__all__ == ["FakeUnitOfWork"]


def test_runtime_package_does_not_import_testing():
    code = (
        "import sys, sqlalchemy_bind_manager, sqlalchemy_bind_manager.uow, "
        "sqlalchemy_bind_manager.repository, sqlalchemy_bind_manager.exceptions; "
        "assert 'sqlalchemy_bind_manager.testing' not in sys.modules; "
        "assert 'unittest.mock' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603
