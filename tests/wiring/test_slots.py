import pytest

from sqlalchemy_bind_manager.exceptions import NoActiveTransactionError
from sqlalchemy_bind_manager.uow import AsyncUnitOfWork, RepositorySlot


@pytest.fixture
def is_async(uow_class):
    return uow_class is AsyncUnitOfWork


@pytest.fixture
def counting_slot(repository_class, model_class, is_async):
    """Builds slots recording the unit of work each repository was built for."""

    def make(calls: list):
        def factory(uow):
            calls.append(uow)
            return repository_class(uow=uow, model_class=model_class)

        return RepositorySlot(factory, is_async=is_async)

    return make


async def test_repository_is_built_on_first_access(
    uow_class,
    sa_bind,
    counting_slot,
    repository_class,
    model_class,
    sync_async_cm_wrapper,
):
    calls = []

    class App(uow_class):
        books = counting_slot(calls)

    async with sync_async_cm_wrapper(App([sa_bind]).transaction()) as active_uow:
        assert calls == []
        books = active_uow.books
        assert calls == [active_uow]
        assert isinstance(books, repository_class)
        assert books._model is model_class


async def test_repository_is_cached_per_transaction(
    uow_class, sa_bind, counting_slot, sync_async_cm_wrapper
):
    calls = []

    class App(uow_class):
        books = counting_slot(calls)

    async with sync_async_cm_wrapper(App([sa_bind]).transaction()) as active_uow:
        assert active_uow.books is active_uow.books
        assert len(calls) == 1


async def test_each_transaction_gets_its_own_repository(
    uow_class, sa_bind, counting_slot, sync_async_cm_wrapper
):
    calls = []

    class App(uow_class):
        books = counting_slot(calls)

    uow = App([sa_bind])
    async with sync_async_cm_wrapper(uow.transaction()) as first:
        first_books = first.books
    async with sync_async_cm_wrapper(uow.transaction()) as second:
        second_books = second.books

    assert first_books is not second_books
    assert calls == [first, second]


async def test_slot_outside_transaction_raises(
    uow_class, sa_bind, counting_slot, sync_async_cm_wrapper
):
    calls = []

    class App(uow_class):
        books = counting_slot(calls)

    uow = App([sa_bind])
    with pytest.raises(NoActiveTransactionError):
        uow.books

    assert calls == []

    async with sync_async_cm_wrapper(uow.transaction()) as active_uow:
        active_uow.books
    assert calls == [active_uow]

    # Built inside the block, refused after it
    with pytest.raises(NoActiveTransactionError):
        active_uow.books


def test_class_access_returns_the_slot(uow_class, counting_slot):
    class App(uow_class):
        books = counting_slot([])

    assert isinstance(App.books, RepositorySlot)
    assert App.books.name == "books"


async def test_subclass_replaces_slot(
    uow_class, sa_bind, counting_slot, sync_async_cm_wrapper
):
    parent_calls, child_calls = [], []

    class App(uow_class):
        books = counting_slot(parent_calls)

    class Child(App):
        books = counting_slot(child_calls)

    class GrandChild(Child):
        pass

    async with sync_async_cm_wrapper(Child([sa_bind]).transaction()) as active_uow:
        active_uow.books
    assert child_calls == [active_uow]
    assert parent_calls == []

    async with sync_async_cm_wrapper(App([sa_bind]).transaction()) as active_uow:
        active_uow.books
    assert parent_calls == [active_uow]

    async with sync_async_cm_wrapper(GrandChild([sa_bind]).transaction()) as active_uow:
        active_uow.books
    assert child_calls[-1] is active_uow


def test_mismatched_slot_raises_type_error(uow_class, is_async):
    slot = RepositorySlot(lambda uow: None, is_async=not is_async)
    # The function to use on this kind of unit of work
    expected = "use async_repository()" if is_async else "use repository()"

    with pytest.raises(TypeError, match=r"books") as error:

        class App(uow_class):
            books = slot

    assert expected in str(error.value)


@pytest.mark.parametrize(
    "name",
    [
        "transaction",
        "savepoint",
        "after_commit",
        "_hooks",
        "_key",
        "_repositories",
        "use_session",
    ],
)
def test_reserved_name_raises_type_error(uow_class, is_async, name):
    slot = RepositorySlot(lambda uow: None, is_async=is_async)

    with pytest.raises(TypeError, match=name):
        type("App", (uow_class,), {name: slot})
