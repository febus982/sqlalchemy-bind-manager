"""The queries that load relationships, on every database engine."""

import pytest

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager.repository import (
    CursorReference,
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)

from .relationship_models import (
    Base,
    Book,
    Customer,
    Shelf,
    collect,
    make_books,
    make_customers,
    make_shelves,
)

LOAD = ["author.publisher", "tags"]
CURSOR = CursorReference(column="id", value=3)


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def server_bind(request, databases):
    config = SQLAlchemyConfig(
        engine_url=databases.url("main", is_async=request.param),
        async_engine=request.param,
    )
    async with SQLAlchemyBindManager(config, metadata=Base.metadata) as manager:
        if request.param:
            bind = manager.get_async_bind()
            async with bind.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        else:
            bind = manager.get_sync_bind()
            Base.metadata.create_all(bind.engine)
        yield bind


async def test_load_on_every_database(server_bind, sync_async_wrapper):
    is_async = hasattr(server_bind.engine, "sync_engine")
    repository = SQLAlchemyAsyncRepository if is_async else SQLAlchemyRepository
    books = repository(bind=server_bind, model_class=Book)
    shelves = repository(bind=server_bind, model_class=Shelf)
    call = sync_async_wrapper
    await call(books.save_many(make_books()))
    await call(shelves.save_many(make_shelves()))

    def check(models, ids) -> None:
        assert [book.id for book in models] == ids
        assert all(book.author.publisher is not None for book in models)
        assert [len(book.tags) for book in models] == [2] * len(ids)

    check([await call(books.get(4, load=LOAD))], [4])
    check(await call(books.find(order_by=["id"], load=LOAD)), [1, 2, 3, 4, 5])
    check(
        await collect(books.stream_find(order_by=["id"], batch_size=2, load=LOAD)),
        [1, 2, 3, 4, 5],
    )

    page = await call(books.paginated_find(2, 2, order_by=["id"], load=LOAD))
    check(page.items, [3, 4])
    assert page.page_info.total_items == 5

    page = await call(books.cursor_paginated_find(1, CURSOR, load=LOAD))
    check(page.items, [4])
    page = await call(books.cursor_paginated_find(2, CURSOR, True, load=LOAD))
    check(page.items, [1, 2])
    assert page.page_info.has_next_page
    assert not page.page_info.has_previous_page

    # A collection mapped as `lazy="joined"`
    page = await call(shelves.cursor_paginated_find(2, CURSOR, True))
    assert [(shelf.id, len(shelf.boxes)) for shelf in page.items] == [(1, 2), (2, 2)]
    page = await call(shelves.paginated_find(2, 2, order_by=["id"]))
    assert [(shelf.id, len(shelf.boxes)) for shelf in page.items] == [(3, 2), (4, 2)]


async def test_latest_one_of_many(server_bind, sync_async_wrapper):
    is_async = hasattr(server_bind.engine, "sync_engine")
    repository = SQLAlchemyAsyncRepository if is_async else SQLAlchemyRepository
    customers = repository(bind=server_bind, model_class=Customer)
    call = sync_async_wrapper
    await call(customers.save_many(make_customers()))
    latest = {1: 10, 2: 21, 3: None, 4: 40}

    def check(models, ids) -> None:
        assert [customer.id for customer in models] == ids
        for customer in models:
            for order in (customer.joined_order, customer.default_order):
                assert (order and order.id) == latest[customer.id]

    load = ["default_order"]
    check([await call(customers.get(1, load=load))], [1])
    check(await call(customers.find(order_by=["id"], load=load)), [1, 2, 3, 4])
    stream = customers.stream_find(order_by=["id"], batch_size=2, load=load)
    check(await collect(stream), [1, 2, 3, 4])
    page = await call(customers.paginated_find(2, 1, order_by=["id"], load=load))
    check(page.items, [1, 2])
    page = await call(customers.cursor_paginated_find(2, CURSOR, True, load=load))
    check(page.items, [1, 2])
    page = await call(customers.cursor_paginated_find(2, load=load))
    check(page.items, [1, 2])
