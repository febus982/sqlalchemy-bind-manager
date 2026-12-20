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

import pytest

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind
from sqlalchemy_bind_manager._unit_of_work.async_ import AsyncUnitOfWork
from sqlalchemy_bind_manager._unit_of_work.sync import UnitOfWork
from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    NoActiveTransactionError,
    UnsupportedBindError,
)


@pytest.mark.parametrize(
    "make_binds",
    [
        pytest.param(lambda bind: [], id="empty"),
        pytest.param(lambda bind: [bind, bind], id="two-binds"),
        pytest.param(lambda bind: bind, id="not-a-sequence"),
        pytest.param(lambda bind: None, id="none"),
        pytest.param(lambda bind: ["x"], id="not-a-bind"),
    ],
)
def test_invalid_binds(sa_bind, uow_class, make_binds):
    with pytest.raises(InvalidConfigError):
        uow_class(make_binds(sa_bind))


def test_bind_of_the_wrong_kind(sa_bind):
    wrong_class = (
        UnitOfWork if isinstance(sa_bind, SQLAlchemyAsyncBind) else AsyncUnitOfWork
    )
    with pytest.raises(UnsupportedBindError):
        wrong_class([sa_bind])


async def test_session_without_transaction(sa_bind, uow_class, sync_async_cm_wrapper):
    uow = uow_class([sa_bind])
    assert not uow.is_active
    with pytest.raises(NoActiveTransactionError, match=r"transaction\(\)"):
        async with sync_async_cm_wrapper(uow.use_session()):
            pass  # pragma: no cover


async def test_several_binds_mention_two_phase_commit(sa_bind, uow_class):
    with pytest.raises(InvalidConfigError, match="two-phase commit"):
        uow_class([sa_bind, sa_bind])
