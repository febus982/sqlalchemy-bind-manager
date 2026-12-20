"""
Typing cases for the fake units of work, checked by `mypy --strict` (see
tox.ini). Not collected by pytest: nothing here runs.
"""

from typing import Any, assert_type

from sqlalchemy_bind_manager.testing import FakeAsyncUnitOfWork, FakeUnitOfWork
from tests.type_checks.slots import AppUnitOfWork, SyncUnitOfWork


class CreateOrder:
    def __init__(self, uow: AppUnitOfWork) -> None:
        self.uow = uow


def check_async() -> None:
    fake = FakeAsyncUnitOfWork(AppUnitOfWork)
    assert_type(fake.uow, AppUnitOfWork)
    assert_type(fake.repo("books"), Any)
    assert_type(fake.commits, int)
    assert_type(fake.rollbacks, int)
    CreateOrder(fake.uow)
    # Mock attributes type check
    fake.repo("books").get.return_value = None


def check_sync() -> None:
    fake = FakeUnitOfWork(SyncUnitOfWork, books=object())
    assert_type(fake.uow, SyncUnitOfWork)


def check_kind() -> None:
    FakeUnitOfWork(AppUnitOfWork)  # type: ignore[type-var]
    FakeAsyncUnitOfWork(SyncUnitOfWork)  # type: ignore[type-var]
