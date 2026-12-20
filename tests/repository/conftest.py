import pytest
from sqlalchemy import event

from sqlalchemy_bind_manager._bind_manager import SQLAlchemyAsyncBind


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
