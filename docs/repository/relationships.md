# Relationships

/// admonition | Version 1
    type: note

This page describes version 1, still in development. See the [migration guide](../migration-v1.md).
///

Repositories return models with their columns loaded. Relationships are different: SQLAlchemy loads most of them only
when they are read, and by then the transaction may have ended.

- **Define eager loading in the relationship.** This is the recommended way: you know your data, so you choose how to
  load it, once, in the model.
- **Use `load=` for the relationships that only some callers need.** The model can
  [say how to load them](#choose-how-load-loads-a-relationship). Otherwise, the repository makes a best effort decision.

## Define eager loading in the relationship

Set `lazy` to the strategy that fits the relationship:

```python
class BookModel(Base):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("authors.id"))

    author: Mapped[AuthorModel] = relationship(lazy="joined")
    tags: Mapped[list[TagModel]] = relationship(lazy="selectin")
    reviews: Mapped[list[ReviewModel]] = relationship()
```

Every book now comes with its author and its tags, without `load=`. The reviews keep the default, because few callers
need them.

| Relationship | Recommended mapping | Why |
|---|---|---|
| to a single object, and the model has the foreign key | `lazy="joined"` | one row matches at most, so a join saves a query |
| to a large object shared by many rows | `lazy="selectin"` | a join sends it again with each row |
| one-to-one, and the other model has the foreign key | `lazy="joined"`, if the key is unique | one row matches at most |
| to one of many, such as the latest order | `lazy="joined"`, with the [limit in the relationship](#the-latest-one-of-many) | without the limit, pages miss models |
| to a collection | `lazy="selectin"` | a join repeats the model for each item |
| to a collection too large to load | `lazy="write_only"` | [query it](#collections-too-large-to-load) instead |
| any of them, needed only sometimes | the default, or `lazy="raise"`, with a [hint for `load=`](#choose-how-load-loads-a-relationship) if its choice isn't the best | name it in [`load=`](#load-more-with-load) |

An eager mapping applies to every query of the model, also where nobody reads the relationship. That is its cost, so
leave the relationships that few callers need to `load=`.

### The latest one of many

A customer has many orders, and you want the latest. `order_by` isn't enough: it sorts the orders, but all of them still
match. With a join, the customer is repeated for each order, and pages miss other customers. With `selectin`, all the
orders are read to keep one.

Put the limit in the condition of the relationship, so that only one order matches:

```python
def latest_order_id() -> ScalarSelect[int]:
    newest = aliased(OrderModel)
    return (
        select(newest.id)
        .where(newest.customer_id == CustomerModel.id)
        .order_by(newest.created_at.desc(), newest.id.desc())
        .limit(1)
        .correlate(CustomerModel)
        .scalar_subquery()
    )


class CustomerModel(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(primary_key=True)

    latest_order: Mapped[OrderModel | None] = relationship(
        primaryjoin=lambda: and_(
            OrderModel.customer_id == CustomerModel.id,
            OrderModel.id == latest_order_id(),
        ),
        lazy="joined",
        viewonly=True,
    )
```

- Ordering by the key too chooses one order when two have the same time.
- `viewonly=True` is needed because the relationship only reads: save new orders on their own, or through a collection.
- An index on `customer_id` and `created_at` keeps the subquery fast.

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
sends it again with each book. Map it with `lazy="selectin"`.
///

## Load more with `load=`

Every method that returns models from a query accepts `load`, a list of relationship names:

```python
async with uow.transaction(read_only=True) as active_uow:
    book = await active_uow.books.get(1, load=["author.publisher", "reviews"])

print(book.author.publisher.name)
print(len(book.reviews))
```

- A dot goes through a relationship of a related model: `"author.publisher"` loads the author too.
- `get()`, `get_many()`, `find()`, `stream_find()`, `paginated_find()` and `cursor_paginated_find()` accept it, as a
  keyword argument.
- The calling code doesn't need to know what kind of relationship it is, or that SQLAlchemy loads it.
- It works the same with synchronous and asynchronous repositories, with a unit of work or a bind.

### Choose how `load=` loads a relationship

An eager mapping loads the relationship in every query. To load it only when `load=` names it, and still choose how,
keep the default mapping and set `"bind_manager.load_strategy"` in the `info` of the relationship:

```python
class ProfileModel(Base):
    __tablename__ = "profiles"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)


class UserModel(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    profile: Mapped[ProfileModel | None] = relationship(
        info={"bind_manager.load_strategy": "joined"}
    )
```

| Mapping of `profile` | Query without `load=` | With `load=["profile"]` |
|---|---|---|
| `relationship()` | not loaded | one more query |
| `relationship(lazy="joined")` | joined | joined |
| `relationship(info={"bind_manager.load_strategy": "joined"})` | not loaded | joined |

| Value | What `load=` does | Use it for |
|---|---|---|
| `"joined"` | joins it to the query | a one-to-one whose foreign key is unique in the other model, or [the latest one of many](#the-latest-one-of-many) |
| `"selectin"` | runs one more query | a large object shared by many rows |

- **Use `"joined"` only if one row matches at most.** `load=` can't check it. If several rows match a single object,
  pages miss models, and `stream_find()` returns the same model several times. For a collection, the join
  repeats the model for each item, and `stream_find()` refuses it.
- **Check the spelling of the key.** SQLAlchemy accepts anything in `info`, so a misspelled key is ignored, and `load=`
  makes its best effort decision. A wrong value raises `InvalidConfigError` when `load=` names the relationship.
- If the mapping is eager too, `load=` follows `"bind_manager.load_strategy"`, and the other queries follow the mapping.

### How `load=` chooses

For each relationship, `load=` follows the first of these that is set:

1. `"bind_manager.load_strategy"`, in the `info` of the relationship
2. the mapping, if it is eager
3. a best effort decision:

| Relationship with neither | What `load=` does |
|---|---|
| to a single object, and the model has the foreign key | joins it to the query |
| to a single object, and the other model has the foreign key | runs one more query, because several rows could match |
| to a collection | runs one more query |

The best effort loads the right data, but its queries may not be the best ones. It only sees which side has the foreign
key: it can't know that a one-to-one is safe to join, or that an author has a long biography that a join sends with each
book. If you know better, [say it in the relationship](#choose-how-load-loads-a-relationship). To choose for a
single query, write a [custom method](#what-needs-a-custom-method).

### Relationships that lead back

SQLAlchemy ignores an eager mapping when it leads back to a class it is already loading, or it could load for ever:

- a relationship to the same class, such as the `parent` of a category
- the way back of a relationship, such as the `books` of a book's author

Name these in `load`, one name for each level, also when their mapping is eager: `load=["parent.parent"]`,
`load=["author.books"]`.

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

Reading an attribute can't wait for a query in asynchronous code, so `book.reviews` raises `MissingGreenlet`. SQLAlchemy
2.1 raises it inside a `StatementError`.

If your models inherit from SQLAlchemy's `AsyncAttrs`, you can await the attribute, still inside the block:

```python
from sqlalchemy.ext.asyncio import AsyncAttrs


class Base(AsyncAttrs, DeclarativeBase):
    pass


async with uow.transaction() as active_uow:
    book = await active_uow.books.get(1)
    reviews = await book.awaitable_attrs.reviews
```

### When to use it

Lazy loading is useful when only some code paths need a relationship, for one model. In other cases, prefer an eager
mapping or `load=`:

- **In a loop, it runs one query for each model.** Reading the reviews of 50 books runs 50 queries. Loading them
  eagerly runs one more query in total.
- **It hides queries.** The same line works inside the block, and fails when the code moves after it.
- **It can't run in parallel.** Like the repository methods, it raises `ConcurrentSessionError` while another task or
  thread uses the transaction, so `asyncio.gather()` can't load several relationships. See
  [Concurrency](uow.md#concurrency).

To find the relationships you forgot to load, map them with `lazy="raise"`: reading them then fails everywhere, also
where lazy loading works. `load=` still loads them.

## What does not work

| You try to | What happens | Do this instead |
|---|---|---|
| name a column, or a relationship that doesn't exist | `UnmappedPropertyError` | check the name: type checkers can't |
| name a relationship mapped as `"write_only"` or `"dynamic"` | `InvalidConfigError` | [query the collection](#collections-too-large-to-load) |
| set `"bind_manager.load_strategy"` to anything but `"joined"` or `"selectin"`, and name the relationship in `load=` | `InvalidConfigError` | [use one of them](#choose-how-load-loads-a-relationship) |
| stream a model with a collection mapped as `"joined"`, or loaded that way by `"bind_manager.load_strategy"`, or any relationship mapped as `"subquery"` | `InvalidRequestError` | map it as `"selectin"`, or use the default and `load=`, without a `"joined"` hint |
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
