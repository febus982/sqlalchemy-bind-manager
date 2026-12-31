#  Copyright (c) 2026 Federico Busetti <729029+febus982@users.noreply.github.com>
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


from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import joinedload, selectinload

from sqlalchemy_bind_manager.exceptions import UnmappedPropertyError


async def iterate(stream):
    """Iterates a sync or async stream with `async for`."""
    if isinstance(stream, AsyncIterator):
        async for batch in stream:
            yield batch
    else:
        for batch in stream:
            yield batch


async def names_of(stream) -> list[list[str]]:
    return [[model.name for model in batch] async for batch in iterate(stream)]


@pytest.fixture
def store(repository_class, model_class, active_uow, sync_async_wrapper):
    """Stores a model for each name, and returns their repository."""

    async def store_names(names):
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(repo.save_many([model_class(name=n) for n in names]))
        return repo

    return store_names


async def test_yields_lists_of_batch_size(store):
    repo = await store("abcde")
    stream = repo.stream_find(order_by=["name"], batch_size=2)
    batches = [batch async for batch in iterate(stream)]
    assert all(type(batch) is list for batch in batches)
    assert [[model.name for model in batch] for batch in batches] == [
        ["a", "b"],
        ["c", "d"],
        ["e"],
    ]


async def test_no_empty_list_at_the_end(store):
    repo = await store("abcd")
    stream = repo.stream_find(order_by=["name"], batch_size=2)
    assert await names_of(stream) == [["a", "b"], ["c", "d"]]


async def test_no_results_yields_nothing(store):
    repo = await store("")
    assert await names_of(repo.stream_find()) == []


async def test_filters_and_order(store):
    repo = await store("abcde")
    assert await names_of(repo.stream_find({"name": "c"})) == [["c"]]
    stream = repo.stream_find(order_by=[("name", "desc")])
    assert await names_of(stream) == [["e", "d", "c", "b", "a"]]


async def test_batch_size_ignores_the_page_limit(store):
    repo = await store([f"{n:02}" for n in range(60)])
    assert repo._max_query_limit < 60
    batches = await names_of(repo.stream_find(batch_size=60))
    assert [len(batch) for batch in batches] == [60]


@pytest.mark.parametrize("batch_size", [0, -1])
async def test_invalid_batch_size(store, batch_size):
    repo = await store("a")
    stream = repo.stream_find(batch_size=batch_size)
    with pytest.raises(ValueError, match="batch_size"):
        await names_of(stream)


async def test_unknown_filter(store):
    repo = await store("a")
    stream = repo.stream_find({"nope": 1})
    with pytest.raises(UnmappedPropertyError):
        await names_of(stream)


class BatchError(Exception):
    pass


async def test_failed_savepoint_between_lists(
    store, model_class, active_uow, sync_async_wrapper, sync_async_cm_wrapper
):
    repo = await store("abcde")
    streamed = []
    async for batch in iterate(repo.stream_find(order_by=["model_id"], batch_size=2)):
        # The database decides whether the open query returns the new models
        names = [model.name for model in batch if len(model.name) == 1]
        streamed += names
        if not names:
            continue
        try:
            async with sync_async_cm_wrapper(active_uow.savepoint()):
                new = model_class(name=f"new-{names[0]}")
                await sync_async_wrapper(repo.save(new))
                if "c" in names:
                    raise BatchError
        except BatchError:
            pass

    assert streamed == list("abcde")
    stored = await sync_async_wrapper(repo.find())
    assert sorted(model.name for model in stored) == [*"abcde", "new-a", "new-e"]


async def test_custom_query_of_a_column(store, model_class):
    repo = await store("abcde")
    stream = repo._stream(
        select(model_class.name).order_by(model_class.name), batch_size=2
    )
    assert [batch async for batch in iterate(stream)] == [["a", "b"], ["c", "d"], ["e"]]


async def test_eager_loading_of_collections(store, model_classes, sync_async_wrapper):
    parent, child = model_classes
    repo = await store("")
    await sync_async_wrapper(
        repo.save(parent(name="a", children=[child(name="x"), child(name="y")]))
    )

    stream = repo._stream(select(parent).options(selectinload(parent.children)))
    [[model]] = [batch async for batch in iterate(stream)]
    assert [c.name for c in model.children] == ["x", "y"]

    # A batch could end in the middle of a collection
    stream = repo._stream(select(parent).options(joinedload(parent.children)))
    with pytest.raises(InvalidRequestError, match="yield_per"):
        await names_of(stream)
