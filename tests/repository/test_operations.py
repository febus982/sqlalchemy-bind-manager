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


import asyncio
from collections.abc import AsyncIterator

import pytest

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager.exceptions import (
    ConcurrentSessionError,
    InvalidModelError,
    ModelNotFoundError,
    NoActiveTransactionError,
)
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyRepository,
)
from tests.unit_of_work.core.helpers import TIMEOUT, session_of


class CustomRepository(SQLAlchemyRepository):
    def replace(self, old, new):
        with self._get_session() as session:
            session.delete(old)
            return self.save(new)

    def stream_all(self, batch_size):
        query = self._find_query().execution_options(yield_per=batch_size)
        with self._get_session() as session:
            result = session.scalars(query)
        while True:
            with self._get_session():
                models = result.fetchmany(batch_size)
            if not models:
                return
            yield from models


class CustomAsyncRepository(SQLAlchemyAsyncRepository):
    async def replace(self, old, new):
        async with self._get_session() as session:
            await session.delete(old)
            return await self.save(new)

    async def stream_all(self, batch_size):
        async with self._get_session() as session:
            result = await session.stream_scalars(self._find_query())
        while True:
            async with self._get_session():
                models = await result.fetchmany(batch_size)
            if not models:
                return
            for model in models:
                yield model


@pytest.fixture
def custom_repository_class(sa_bind):
    return (
        CustomAsyncRepository
        if isinstance(sa_bind, SQLAlchemyAsyncBind)
        else CustomRepository
    )


@pytest.fixture
async def stored_names(repository_class, model_class, transaction, sync_async_wrapper):
    """The names of five models stored by an earlier transaction."""
    names = list("abcde")
    async with transaction() as active_uow:
        repo = repository_class(uow=active_uow, model_class=model_class)
        await sync_async_wrapper(repo.save_many([model_class(name=n) for n in names]))
    return names


async def _next(generator):
    if isinstance(generator, AsyncIterator):
        return await anext(generator)
    return next(generator)


async def _remaining_names(generator) -> list[str]:
    if isinstance(generator, AsyncIterator):
        return [model.name async for model in generator]
    return [model.name for model in generator]


async def test_many_accept_generators(
    repository_class, model_class, active_uow, sync_async_wrapper
):
    repo = repository_class(uow=active_uow, model_class=model_class)
    saved = await sync_async_wrapper(
        repo.save_many(model_class(name=name) for name in ("a", "b"))
    )
    assert [model.name for model in saved] == ["a", "b"]
    assert all(model.model_id is not None for model in saved)

    await sync_async_wrapper(repo.delete_many(model for model in saved))
    assert await sync_async_wrapper(repo.find()) == []


async def test_invalid_model_in_a_generator(
    repository_class, model_classes, active_uow, sync_async_wrapper
):
    repo = repository_class(uow=active_uow, model_class=model_classes[0])
    models = [model_classes[0](name="a"), model_classes[1](name="b")]
    with pytest.raises(InvalidModelError):
        await sync_async_wrapper(repo.save_many(model for model in models))
    assert not session_of(active_uow).new


@pytest.mark.parametrize(
    ["method", "get_argument"],
    [
        ("get", lambda model: model.model_id),
        ("get_many", lambda model: [model.model_id]),
        ("save", lambda model: model),
        ("save_many", lambda model: [model]),
        ("delete", lambda model: model),
        ("delete_many", lambda model: [model]),
        ("find", lambda model: {"name": model.name}),
        ("paginated_find", lambda model: 10),
        ("cursor_paginated_find", lambda model: 10),
    ],
)
async def test_methods_are_refused_while_in_use(
    repository_class,
    model_class,
    active_uow,
    hold_operation,
    sync_async_wrapper,
    method,
    get_argument,
):
    repo = repository_class(uow=active_uow, model_class=model_class)
    model = await sync_async_wrapper(repo.save(model_class(name="a")))

    await hold_operation(active_uow)
    with pytest.raises(ConcurrentSessionError):
        await sync_async_wrapper(getattr(repo, method)(get_argument(model)))
    await hold_operation.release()

    assert await sync_async_wrapper(repo.find()) == [model]


async def test_methods_release_the_guard(
    repository_class, model_class, active_uow, sync_async_wrapper
):
    repo = repository_class(uow=active_uow, model_class=model_class)
    with pytest.raises(ModelNotFoundError):
        await sync_async_wrapper(repo.get(1))

    async def find():
        return await sync_async_wrapper(repo.find())

    async with asyncio.timeout(TIMEOUT):
        assert await asyncio.create_task(find()) == []


async def test_custom_method_is_reentrant(
    custom_repository_class, model_class, active_uow, sync_async_wrapper
):
    repo = custom_repository_class(uow=active_uow, model_class=model_class)
    old = await sync_async_wrapper(repo.save(model_class(name="old")))
    new = await sync_async_wrapper(repo.replace(old, model_class(name="new")))
    assert await sync_async_wrapper(repo.find()) == [new]


async def test_streaming_method_stopped_early(
    custom_repository_class, model_class, transaction, stored_names, sync_async_wrapper
):
    async def read_one(generator) -> str:
        if isinstance(generator, AsyncIterator):
            async for model in generator:
                break
        else:
            for model in generator:
                break
        return model.name

    async with transaction() as active_uow:
        repo = custom_repository_class(uow=active_uow, model_class=model_class)
        # Referenced until the end, so it stays suspended instead of being closed
        generator = repo.stream_all(2)
        async with asyncio.timeout(TIMEOUT):
            assert await asyncio.create_task(read_one(generator)) in stored_names
        assert len(await sync_async_wrapper(repo.find())) == 5
        await sync_async_wrapper(repo.save(model_class(name="new")))

    async with transaction() as active_uow:
        models = await sync_async_wrapper(
            custom_repository_class(uow=active_uow, model_class=model_class).find()
        )
        assert sorted(model.name for model in models) == [*stored_names, "new"]


async def test_streaming_method_interleaved(
    custom_repository_class, model_class, transaction, stored_names, sync_async_wrapper
):
    async with transaction() as active_uow:
        repo = custom_repository_class(uow=active_uow, model_class=model_class)
        generator = repo.stream_all(2)
        first = await _next(generator)
        new = await sync_async_wrapper(repo.save(model_class(name="new")))
        assert new.model_id is not None

        names = [first.name, *await _remaining_names(generator)]
        # The database decides whether the query also returns the new model
        assert sorted(name for name in names if name != "new") == stored_names


@pytest.mark.parametrize("sa_bind", ["async"], indirect=True)
async def test_streaming_method_with_wait_for(
    custom_repository_class, model_class, transaction, stored_names
):
    async with transaction() as active_uow:
        repo = custom_repository_class(uow=active_uow, model_class=model_class)
        generator = repo.stream_all(2)
        # Exercises the guard only on Python 3.11, which runs it in a child task:
        # from 3.12 `wait_for` runs it in the task of the caller
        first = await asyncio.wait_for(anext(generator), TIMEOUT)

        assert len(await repo.find()) == 5
        names = [first.name, *await _remaining_names(generator)]
        assert sorted(names) == stored_names


async def test_streaming_method_after_the_block(
    custom_repository_class, model_class, transaction, stored_names
):
    async with transaction() as active_uow:
        generator = custom_repository_class(
            uow=active_uow, model_class=model_class
        ).stream_all(2)
        await _next(generator)

    await _next(generator)  # Already fetched, with the first one
    with pytest.raises(NoActiveTransactionError):
        await _next(generator)
