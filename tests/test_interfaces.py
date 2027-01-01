from collections.abc import AsyncGenerator, Generator
from inspect import signature
from typing import Protocol, runtime_checkable

from sqlalchemy_bind_manager._repository.common import MODEL
from sqlalchemy_bind_manager.repository import (
    SQLAlchemyAsyncRepository,
    SQLAlchemyAsyncRepositoryInterface,
    SQLAlchemyRepository,
    SQLAlchemyRepositoryInterface,
)


@runtime_checkable
class RuntimeRepoProtocol(SQLAlchemyRepositoryInterface, Protocol): ...


@runtime_checkable
class RuntimeAsyncRepoProtocol(SQLAlchemyAsyncRepositoryInterface, Protocol): ...


def test_interfaces():
    assert "stream_find" in dir(SQLAlchemyRepositoryInterface)
    assert issubclass(SQLAlchemyRepository, RuntimeRepoProtocol)
    assert issubclass(SQLAlchemyAsyncRepository, RuntimeAsyncRepoProtocol)

    sync_methods = [
        method
        for method in dir(SQLAlchemyRepositoryInterface)
        if method.startswith("_") is False
    ]
    async_methods = [
        method
        for method in dir(SQLAlchemyAsyncRepositoryInterface)
        if method.startswith("_") is False
    ]

    assert sync_methods == async_methods

    for method in sync_methods:
        # Concrete sync signature is the same as sync protocol signature
        assert signature(getattr(SQLAlchemyRepository, method)) == signature(
            getattr(SQLAlchemyRepositoryInterface, method)
        )
        # Concrete async signature is the same as async protocol signature
        assert signature(getattr(SQLAlchemyAsyncRepository, method)) == signature(
            getattr(SQLAlchemyAsyncRepositoryInterface, method)
        )
        # Sync protocol signature is the same as async protocol signature
        sync_signature = signature(getattr(SQLAlchemyRepositoryInterface, method))
        async_signature = signature(getattr(SQLAlchemyAsyncRepositoryInterface, method))
        if method == "stream_find":
            # Called without `await`, so the iterators have different types
            assert (
                sync_signature.return_annotation == Generator[list[MODEL], None, None]
            )
            assert (
                async_signature.return_annotation == AsyncGenerator[list[MODEL], None]
            )
            assert async_signature.parameters == sync_signature.parameters
        else:
            assert async_signature == sync_signature
