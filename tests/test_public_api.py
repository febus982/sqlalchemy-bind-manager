import sqlalchemy_bind_manager
from sqlalchemy_bind_manager import repository, uow


def test_uow_exports():
    assert sorted(uow.__all__) == [
        "AsyncUnitOfWork",
        "RepositorySlot",
        "UnitOfWork",
        "async_repository",
        "repository",
    ]


def test_repository_exports():
    assert sorted(repository.__all__) == [
        "CursorCodec",
        "CursorPageInfo",
        "CursorPaginatedResult",
        "CursorPosition",
        "LooseCursorCodec",
        "PageInfo",
        "PaginatedResult",
        "SQLAlchemyAsyncRepository",
        "SQLAlchemyAsyncRepositoryInterface",
        "SQLAlchemyRepository",
        "SQLAlchemyRepositoryInterface",
        "StrictCursorCodec",
    ]
    assert not hasattr(repository, "UnitOfWork")
    assert not hasattr(repository, "AsyncUnitOfWork")


def test_package_exports():
    assert sqlalchemy_bind_manager.__all__ == [
        "SQLAlchemyAsyncBind",
        "SQLAlchemyBind",
        "SQLAlchemyBindManager",
        "SQLAlchemyConfig",
    ]
    assert hasattr(sqlalchemy_bind_manager, "SQLAlchemyBind")
    assert hasattr(sqlalchemy_bind_manager, "SQLAlchemyAsyncBind")
