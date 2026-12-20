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

from sqlalchemy import func, select, text

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.async_ import AsyncUnitOfWork
from sqlalchemy_bind_manager._unit_of_work.sync import UnitOfWork

TIMEOUT = 5


def new_uow(bind):
    return (AsyncUnitOfWork if isinstance(bind, SQLAlchemyAsyncBind) else UnitOfWork)(
        [bind]
    )


async def count_rows(bind, model_class, cm_wrapper, wrapper) -> int:
    async with cm_wrapper(new_uow(bind).transaction()) as active_uow:
        return await wrapper(
            active_uow.session.scalar(select(func.count()).select_from(model_class))
        )


async def create_item_table(uow, cm_wrapper, wrapper) -> None:
    async with cm_wrapper(uow.transaction()) as active_uow:
        await wrapper(
            active_uow.session.execute(
                text("CREATE TABLE item (id INTEGER PRIMARY KEY)")
            )
        )


async def count_items(uow, cm_wrapper, wrapper) -> int:
    async with cm_wrapper(uow.transaction()) as active_uow:
        result = await wrapper(active_uow.session.execute(text("SELECT id FROM item")))
        return len(result.all())


# Much slower than the timeouts of the tests, but bounded: no thread runs for long
slow_query = text(
    "WITH RECURSIVE c(x) AS "
    "(SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 3000000) "
    "SELECT count(*) FROM c"
)
