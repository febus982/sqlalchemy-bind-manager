# Relationships

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](../migration-v1.md).
///

Repositories return models with their columns loaded. Relationships are different: SQLAlchemy loads most of them only
when they are read, and by then the transaction may have ended. Name the ones you need when you ask for the models.

## Load what you need

Every method that returns models from a query accepts `load`, a list of relationship names:

```python
async with uow.transaction(read_only=True) as active_uow:
    book = await active_uow.books.get(1, load=["author.publisher", "tags"])

print(book.author.publisher.name)
print(len(book.tags))
```

- A dot goes through a relationship of a related model: `"author.publisher"` loads the author too.
- `get()`, `get_many()`, `find()`, `stream_find()`, `paginated_find()` and `cursor_paginated_find()` accept it, as a
  keyword argument.
- The repository chooses the query. The calling code doesn't need to know what kind of relationship it is, or
  that SQLAlchemy loads it.
- It works the same with synchronous and asynchronous repositories, with a unit of work or a bind.

`load=` is the recommended way to read relationships: it works everywhere, and doesn't run a query for each model.

## Lazy loading

A relationship that was not loaded is lazy: reading it runs a query, if the model still belongs to an open session.
This is where it works:

| Where you read the relationship | Synchronous | Asynchronous |
|---|---|---|
| inside a unit of work block, read-only ones included | works | only with `await`, see below |
| after the block | `DetachedInstanceError` | `DetachedInstanceError` |
| after a call of a repository [built with a bind](usage.md#repositories-built-with-a-bind) | `DetachedInstanceError` | `DetachedInstanceError` |
| in the loop of `stream_find()`, with a bind | works | only with `await`, see below |
| anywhere, if it is already loaded, or was assigned before `save()` | works, without a query | works, without a query |

### Asynchronous repositories

Reading an attribute can't wait for a query in asynchronous code, so `book.tags` raises `MissingGreenlet`. SQLAlchemy
2.1 raises it inside a `StatementError`.

If your models inherit from SQLAlchemy's `AsyncAttrs`, you can await the attribute, still inside the block:

```python
from sqlalchemy.ext.asyncio import AsyncAttrs


class Base(AsyncAttrs, DeclarativeBase):
    pass


async with uow.transaction() as active_uow:
    book = await active_uow.books.get(1)
    tags = await book.awaitable_attrs.tags
```

### When to use it

Lazy loading is useful when only some code paths need a relationship, for one model. In other cases, prefer `load=`:

- **In a loop, it runs one query for each model.** Reading the tags of 50 books runs 50 queries. `load=["tags"]` runs
  one more query in total.
- **It hides queries.** The same line works inside the block, and fails when the code moves after it.
- **Nothing checks for concurrent use.** Lazy loading doesn't go through the repository, so the unit of work can't
  refuse two tasks or threads that use the session at the same time.

To find the relationships you forgot to name, map them with `lazy="raise"`: reading them then fails everywhere, also
where lazy loading works. `load=` still loads them.

## Choose a strategy

`load=` follows the mapping of each relationship, so you decide once, in the model:

| Relationship | Recommended mapping | What `load=` does |
|---|---|---|
| to a single object, needed sometimes | the default, or `lazy="raise"` | joins it to the query |
| to a collection, needed sometimes | the default, or `lazy="raise"` | runs one more query, as `selectinload()` |
| to a single object, needed every time | `lazy="joined"` | nothing more, except [below](#relationships-that-lead-back) |
| to a collection, needed every time | `lazy="selectin"` | nothing more, except [below](#relationships-that-lead-back) |
| to a collection too large to load | `lazy="write_only"` | refuses it: [query it](#collections-too-large-to-load) |

```python
class BookModel(Base):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("authors.id"))

    author: Mapped[AuthorModel] = relationship(lazy="joined")
    tags: Mapped[list[TagModel]] = relationship(lazy="raise")
```

Here every book comes with its author, and with its tags only when `load=["tags"]` asks for them.

An eager mapping, `"joined"` or `"selectin"`, applies to every query of the model, also where nobody reads the
relationship. Start with the default, and use `load=` where the data is needed.

"Single object" means that the model has the foreign key, as a book has an `author_id`. When the other model has it, and
the relationship is mapped with `uselist=False`, such as the latest order of a customer, treat it as a collection:
`load=` runs one more query, and `lazy="selectin"` is the recommended eager mapping. Several rows could match, and a
join would repeat the customer for each one, so pages would miss other customers.

### Relationships that lead back

SQLAlchemy ignores an eager mapping when it leads back to a class it is already loading, or it could load for ever:

- a relationship to the same class, such as the `parent` of a category
- the way back of a relationship, such as the `books` of a book's author

Name these in `load`, one name for each level, also when their mapping is eager: `load=["parent.parent"]`,
`load=["author.books"]`.

/// details | Why join single objects, and not collections?
    type: tip

These are the queries that load 50 books, with 10 tags and 10 reviews each:

| Load | Joined | Selected |
|---|---|---|
| the author | 1 query, 50 rows | 2 queries, 50 rows in the first |
| the author and its publisher | 1 query, 50 rows | 3 queries, 50 rows in the first |
| the tags | 1 query, 500 rows | 2 queries, 50 rows in the first |
| the tags and the reviews | 1 query, 5000 rows | 3 queries, 50 rows in the first |

Joining a single object adds columns to each row, and saves a query. Joining a collection repeats the book for each
item, and joining two of them repeats it for each combination.

One case is better selected: a large object shared by many rows, such as an author with a long biography, because a join
sends it again with each book. Map it with `lazy="selectin"` if you need it every time, or write a
[custom method](#what-needs-a-custom-method) with `selectinload()`.
///

## What does not work

| You try to | What happens | Do this instead |
|---|---|---|
| name a column, or a relationship that doesn't exist | `UnmappedPropertyError` | check the name: type checkers can't |
| name a relationship mapped as `"write_only"` or `"dynamic"` | `InvalidConfigError` | [query the collection](#collections-too-large-to-load) |
| stream a model with a collection mapped as `"joined"`, or any relationship mapped as `"subquery"` | `InvalidRequestError` | map it as `"selectin"`, or use the default and `load=` |
| map several collections of a model as `"joined"` | it works, but the rows multiply | map them as `"selectin"` |
| refresh a relationship that is already loaded | `load=` keeps the loaded data | read it in a new transaction |
| read a `"dynamic"` relationship in asynchronous code | `MissingGreenlet`, as for lazy loading | map it as `"write_only"` |

### Collections too large to load

Map them as `lazy="write_only"`, which `WriteOnlyMapped` sets by itself, and select the items you need in a
[custom method](custom.md):

```python
class ReaderModel(Base):
    __tablename__ = "readers"

    id: Mapped[int] = mapped_column(primary_key=True)
    loans: WriteOnlyMapped[LoanModel] = relationship()


class ReaderRepository(SQLAlchemyAsyncRepository[ReaderModel]):
    _model = ReaderModel

    async def latest_loans(self, reader: ReaderModel) -> list[LoanModel]:
        stmt = reader.loans.select().order_by(LoanModel.id.desc()).limit(10)
        async with self._use_session() as session:
            return list(await session.scalars(stmt))
```

### What needs a custom method

`load=` loads whole relationships of the repository's model. For anything else, add SQLAlchemy's loader options to a
query in a [custom method](custom.md), so that only the repository depends on them:

- part of a collection, such as `selectinload(BookModel.tags.and_(TagModel.active))`
- some of the columns, with `load_only()`
- another strategy for a single query
- a relationship that only a subclass of the model has
