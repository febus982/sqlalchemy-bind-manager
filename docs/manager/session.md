`get_session()` returns a session that can be used exactly like a plain SQLAlchemy session, except that you have
to begin the transaction explicitly. The recommendation, however, is to use a [unit of work](../repository/uow.md):
it creates and closes the session for you, with typed repositories, read-only transactions and after-commit hooks.

When you need a plain session, use the `get_session()` and `session.begin()` context managers, so you don't need to
manage the session life cycle:

```python
# Persist an object
o = MyModel(name="John")
with sa_manager.get_session() as session, session.begin():
    session.add(o)

# We can also get the `session_class` property of the bind,
# but this is not recommended.
with sa_manager.get_sync_bind().session_class() as session, session.begin():
    session.add(o)
```

`session.begin()` commits when the block ends, and rolls back if it raises an exception.

/// note | Why is `session.begin()` required?

The bind manager sets `autobegin=False`, unless you provide a value in `session_options`. Using a session
without beginning a transaction, also only to read, raises `InvalidRequestError`.
///

## Note on multithreaded applications

Global variables are shared between different threads in python. If your application uses
multiple threads, like spawning a thread per request, then you should not store an
initialised session in a global variable, otherwise the state of your models will be shared
among the threads and produce undesired changes in the database.

This is **not** thread safe:

/// note | db.py (a module to have an easy to use session)
```python
sa_manager = SQLAlchemyBindManager(some_config)

session = sa_manager.get_session()
```
///


/// note | some_other_module.py
```python
from db import session

with session.begin():
    session.add(model)
```
///


This instead would be thread safe:

/// note | db.py (a module to have an easy to use SQLAlchemyBindManager)
```python
sa_manager = SQLAlchemyBindManager(some_config)
```
///

/// note | some_other_module.py
```python
from db import sa_manager

def do_something():
    with sa_manager.get_session() as session, session.begin():
        session.add(model)

do_something()
```

As long as the `session` variable has no global scope it will be safe.
///

If you truly need to have a long-lived session in a variable with global scope,
you'll need to use a scoped session like this:

```python
from sqlalchemy.orm import scoped_session

session = scoped_session(sa_manager.get_sync_bind().session_class)
```

Handling the life cycle of scoped sessions is not supported by this documentations.
Please refer to [SQLAlchemy documentation](https://docs.sqlalchemy.org/en/20/orm/contextual.html)
about this.

/// tip | The unit of work handles the session life cycle for you

A [unit of work](../repository/uow.md) creates a session for each transaction, and closes it when the block ends,
with typed repositories, read-only transactions and after-commit hooks.
///
