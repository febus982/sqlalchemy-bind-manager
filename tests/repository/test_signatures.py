"""
The same parameter has the same name, position and kind in every method. The
interfaces are compared with the repositories in `tests/test_interfaces.py`.
"""

from inspect import Parameter, signature

import pytest

from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)

SIGNATURES = {
    "find": "search_params=None, order_by=None, *, load=None",
    "stream_find": ("search_params=None, order_by=None, *, batch_size=100, load=None"),
    "paginated_find": (
        "search_params=None, order_by=None, items_per_page=50, page=1, *, load=None"
    ),
    "cursor_paginated_find": (
        "search_params=None, order_by=None, items_per_page=50, cursor=None, *, "
        "load=None, find_before_cursor=False, count_total=False"
    ),
    "_stream": "stmt, *, batch_size=100",
    "_find_query": "search_params=None, order_by=None",
    "_count_query": "stmt",
    "_paginate_query_by_page": "stmt, items_per_page, page",
    "_cursor_paginated_query": (
        "stmt, search_params=None, order_by=None, items_per_page=None, cursor=None, "
        "*, find_before_cursor=False"
    ),
    "_build_cursor_page": (
        "rows, total_items, search_params=None, order_by=None, items_per_page=None, "
        "cursor=None, *, find_before_cursor=False"
    ),
    "_fail_if_invalid_models": "instances",
}


@pytest.mark.parametrize(
    "repository", [SQLAlchemyRepository, SQLAlchemyAsyncRepository]
)
@pytest.mark.parametrize("method", SIGNATURES)
def test_signature(repository, method):
    full = signature(getattr(repository, method))
    parameters = [
        parameter.replace(annotation=Parameter.empty)
        for parameter in list(full.parameters.values())[1:]
    ]
    bare = full.replace(parameters=parameters, return_annotation=Parameter.empty)
    assert str(bare) == f"({SIGNATURES[method]})"
