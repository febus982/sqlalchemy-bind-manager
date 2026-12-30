"""Models whose primary key has different names in the model and in the table."""

import pytest

from .relationship_models import Edition


@pytest.fixture
def editions(store, repository_class):
    """A repository of 5 editions, whose `number` is the column `id`."""
    return repository_class(bind=store, model_class=Edition)


def test_model_pk_is_the_attribute(editions):
    assert editions._model_pk() == "number"


@pytest.mark.parametrize("load", [None, ["book"]])
async def test_get_many(editions, sync_async_wrapper, load):
    models = await sync_async_wrapper(editions.get_many([2, 4, 9], load=load))
    assert sorted(edition.number for edition in models) == [2, 4]


async def test_cursor_pages(editions, sync_async_wrapper):
    """The cursors of the first page, asked without one, lead to the others."""
    page = await sync_async_wrapper(editions.cursor_paginated_find(2))
    assert [edition.number for edition in page.items] == [1, 2]
    assert page.page_info.end_cursor.column == "number"
    assert page.page_info.end_cursor.value == 2

    page = await sync_async_wrapper(
        editions.cursor_paginated_find(2, page.page_info.end_cursor)
    )
    assert [edition.number for edition in page.items] == [3, 4]

    page = await sync_async_wrapper(
        editions.cursor_paginated_find(2, page.page_info.start_cursor, True)
    )
    assert [edition.number for edition in page.items] == [1, 2]
