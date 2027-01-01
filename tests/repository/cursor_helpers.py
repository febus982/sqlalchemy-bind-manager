"""Shared by the tests of cursor pages."""

from typing import Any

from sqlalchemy import inspect

from sqlalchemy_bind_manager._repository.cursors import CursorPosition
from sqlalchemy_bind_manager._repository.cursors.pagination import full_order
from sqlalchemy_bind_manager._repository.cursors.query_hash import query_hash


def cursor_at(repo, *values: Any, order_by=None, search_params=None) -> str:
    """The cursor of a position chosen by the test, which may have no row."""
    query = query_hash(repo._model, search_params, full_order(repo._model, order_by))
    return repo._cursor_codec.encode(CursorPosition(values=values, query=query))


def key(model) -> tuple:
    """The primary key: two sessions have different objects for the same row."""
    return inspect(model).identity


async def read_pages(call, repo, size: int, **query: Any) -> list:
    """
    Reads every page, following the cursors to the end and back, and checks that
    both directions agree.

    :param call: the `sync_async_wrapper` fixture
    :return: the models, in order
    """
    page = await call(
        repo.cursor_paginated_find(items_per_page=size, count_total=True, **query)
    )
    total = page.page_info.total_items
    assert not page.page_info.has_previous_page
    models = list(page.items)
    while page.page_info.has_next_page:
        end = page.page_info.end_cursor
        page = await call(
            repo.cursor_paginated_find(items_per_page=size, cursor=end, **query)
        )
        assert page.page_info.has_previous_page
        models += page.items
        assert len(models) <= total, "Rows are repeated"

    before = models[: len(models) - len(page.items)]
    backwards: list = []
    while page.page_info.has_previous_page:
        start = page.page_info.start_cursor
        page = await call(
            repo.cursor_paginated_find(
                items_per_page=size, cursor=start, find_before_cursor=True, **query
            )
        )
        assert page.page_info.has_next_page
        backwards = page.items + backwards
        assert len(backwards) <= len(before), "Rows are repeated"
    assert [key(model) for model in backwards] == [key(model) for model in before]
    return models
