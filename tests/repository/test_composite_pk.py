from typing import ClassVar

import pytest
from sqlalchemy import Column, Integer, String
from sqlalchemy.orm import clear_mappers

from sqlalchemy_bind_manager import (
    SQLAlchemyBindManager,
    SQLAlchemyConfig,
)
from sqlalchemy_bind_manager.repository import SQLAlchemyRepository


@pytest.fixture
def sa_manager() -> SQLAlchemyBindManager:
    config = SQLAlchemyConfig(
        engine_url="sqlite://",
        engine_options=dict(connect_args={"check_same_thread": False}),
        session_options=dict(expire_on_commit=False),
    )
    yield SQLAlchemyBindManager(config)
    clear_mappers()


@pytest.fixture
def model_class_composite_pk(sa_manager) -> type:
    default_bind = sa_manager.get_sync_bind()

    class MyModel(default_bind.declarative_base):
        __tablename__ = "mymodel"
        # required in order to access columns with server defaults
        # or SQL expression defaults, subsequent to a flush, without
        # triggering an expired load
        __mapper_args__: ClassVar = {"eager_defaults": True}

        model_id = Column(Integer, primary_key=True)
        model_other_id = Column(Integer, primary_key=True)
        name = Column(String)

    default_bind.registry_mapper.metadata.create_all(default_bind.engine)

    return MyModel


@pytest.fixture
def repository_class(model_class_composite_pk) -> type[SQLAlchemyRepository]:
    class MyRepository(SQLAlchemyRepository[model_class_composite_pk]):
        _model = model_class_composite_pk

    return MyRepository


def test_cannot_use_models_with_composite_pk(repository_class, sa_manager):
    repo = repository_class(sa_manager.get_sync_bind())
    with pytest.raises(NotImplementedError):
        repo._model_pk()
