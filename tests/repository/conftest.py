import pytest
from sqlalchemy import event

from sqlalchemy_bind_manager import SQLAlchemyBindManager, SQLAlchemyConfig
from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind, SQLAlchemyBind

from .relationship_models import Base, Edition, make_books, make_seats, make_shelves


@pytest.fixture
def engine_events(sa_bind):
    """The commits and rollbacks run on the engine, in order."""
    engine = (
        sa_bind.engine.sync_engine
        if isinstance(sa_bind, SQLAlchemyAsyncBind)
        else sa_bind.engine
    )
    events: list[str] = []
    event.listen(engine, "commit", lambda connection: events.append("commit"))
    event.listen(engine, "rollback", lambda connection: events.append("rollback"))
    return events


@pytest.fixture
async def store(sa_bind, transaction, sync_async_cm_wrapper):
    """
    A bind whose database has 5 books and 5 shelves. Each book has an edition
    and two seats.
    """
    if isinstance(sa_bind, SQLAlchemyBind):
        Base.metadata.create_all(sa_bind.engine)
    else:
        async with sa_bind.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    async with (
        transaction() as active_uow,
        sync_async_cm_wrapper(active_uow.use_session()) as session,
    ):
        for book in make_books():
            edition = Edition(number=book.id, book=book)
            session.add_all([book, edition, *make_seats(book)])
        session.add_all(make_shelves())
    return sa_bind


@pytest.fixture
def statements(store):
    """The statements run on the engine from now on."""
    engine = getattr(store.engine, "sync_engine", store.engine)
    statements: list[str] = []
    event.listen(
        engine,
        "after_cursor_execute",
        lambda connection, cursor, statement, *args: statements.append(statement),
    )
    return statements


@pytest.fixture(params=[False, True], ids=["sync", "async"])
async def server_bind(request, databases):
    """A bind for each database engine, sync and async, with empty tables."""
    config = SQLAlchemyConfig(
        engine_url=databases.url("main", is_async=request.param),
        async_engine=request.param,
    )
    async with SQLAlchemyBindManager(config, metadata=Base.metadata) as manager:
        if request.param:
            bind = manager.get_async_bind()
            async with bind.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        else:
            bind = manager.get_sync_bind()
            Base.metadata.create_all(bind.engine)
        yield bind
