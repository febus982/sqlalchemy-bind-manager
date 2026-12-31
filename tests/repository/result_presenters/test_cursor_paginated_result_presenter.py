import pytest

from sqlalchemy_bind_manager._repository.result_presenters import (
    CursorPaginatedResultPresenter,
)

ITEM, OTHER_SIDE = False, True


@pytest.mark.parametrize(
    ("find_before_cursor", "rows", "items", "has_previous_page", "has_next_page"),
    [
        (False, [], [], False, False),
        (False, [("a", ITEM), ("b", ITEM)], ["a", "b"], False, False),
        (False, [("a", ITEM), ("b", ITEM), ("c", ITEM)], ["a", "b"], False, True),
        (False, [("a", OTHER_SIDE), ("b", ITEM)], ["b"], True, False),
        (False, [("a", OTHER_SIDE)], [], True, False),
        (
            False,
            [("a", OTHER_SIDE), ("b", ITEM), ("c", ITEM), ("d", ITEM)],
            ["b", "c"],
            True,
            True,
        ),
        (True, [], [], False, False),
        (True, [("a", ITEM), ("b", ITEM)], ["a", "b"], False, False),
        (True, [("a", ITEM), ("b", ITEM), ("c", ITEM)], ["b", "c"], True, False),
        (True, [("a", ITEM), ("b", OTHER_SIDE)], ["a"], False, True),
        (True, [("a", OTHER_SIDE)], [], False, True),
        (
            True,
            [("a", ITEM), ("b", ITEM), ("c", ITEM), ("d", OTHER_SIDE)],
            ["b", "c"],
            True,
            True,
        ),
    ],
)
def test_page(find_before_cursor, rows, items, has_previous_page, has_next_page):
    result = CursorPaginatedResultPresenter.build_result(
        rows=[(item, side, (item,)) for item, side in rows],
        total_items_count=10,
        items_per_page=2,
        find_before_cursor=find_before_cursor,
        encode_cursor=lambda values: values[0].upper(),
    )
    assert result.items == items
    assert result.page_info.total_items == 10
    assert result.page_info.items_per_page == 2
    assert result.page_info.has_previous_page is has_previous_page
    assert result.page_info.has_next_page is has_next_page
    assert result.page_info.start_cursor == (items[0].upper() if items else None)
    assert result.page_info.end_cursor == (items[-1].upper() if items else None)
