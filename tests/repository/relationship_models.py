"""Models with relationships, for the tests that load them."""

from collections.abc import AsyncIterator

from sqlalchemy import ForeignKey, ScalarSelect, String, and_, inspect, select
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    aliased,
    mapped_column,
    relationship,
)


class Base(AsyncAttrs, DeclarativeBase):
    pass


class Publisher(Base):
    __tablename__ = "publishers"
    id: Mapped[int] = mapped_column(primary_key=True)


class Award(Base):
    __tablename__ = "awards"
    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("authors.id"))


class Author(Base):
    __tablename__ = "authors"
    id: Mapped[int] = mapped_column(primary_key=True)
    publisher_id: Mapped[int] = mapped_column(ForeignKey("publishers.id"))
    publisher: Mapped[Publisher] = relationship()
    awards: Mapped[list[Award]] = relationship()


class Tag(Base):
    __tablename__ = "tags"
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))


class Book(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(50), default="")
    author_id: Mapped[int] = mapped_column(ForeignKey("authors.id"))
    author: Mapped[Author] = relationship()
    tags: Mapped[list[Tag]] = relationship()


class Shelf(Base):
    __tablename__ = "shelves"
    id: Mapped[int] = mapped_column(primary_key=True)
    boxes: Mapped[list["Box"]] = relationship(lazy="joined")


class Box(Base):
    __tablename__ = "boxes"
    id: Mapped[int] = mapped_column(primary_key=True)
    shelf_id: Mapped[int] = mapped_column(ForeignKey("shelves.id"))


class Edition(Base):
    """Its key has different names in the model and in the table."""

    __tablename__ = "editions"
    number: Mapped[int] = mapped_column("id", primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    book: Mapped[Book] = relationship()


class Seat(Base):
    """A model with a composite key."""

    __tablename__ = "seats"
    row: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(unique=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    book: Mapped[Book] = relationship()


class Card(Base):
    __tablename__ = "cards"
    id: Mapped[int] = mapped_column(primary_key=True)
    reader_id: Mapped[int] = mapped_column(ForeignKey("readers.id"))


class Reader(Base):
    """The same collection, mapped in the ways that restrict its loading."""

    __tablename__ = "readers"
    id: Mapped[int] = mapped_column(primary_key=True)
    cards: Mapped[list[Card]] = relationship(lazy="raise")
    dynamic_cards = relationship(Card, lazy="dynamic", viewonly=True)
    write_only_cards = relationship(Card, lazy="write_only", viewonly=True)
    subquery_cards = relationship(Card, lazy="subquery", viewonly=True)


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    day: Mapped[int]


def latest_order_id() -> ScalarSelect[int]:
    newest = aliased(Order)
    return (
        select(newest.id)
        .where(newest.customer_id == Customer.id)
        .order_by(newest.day.desc(), newest.id.desc())
        .limit(1)
        .correlate(Customer)
        .scalar_subquery()
    )


def is_latest_order():
    return and_(Order.customer_id == Customer.id, Order.id == latest_order_id())


class Customer(Base):
    """One of many orders, limited in the relationship as the documentation says."""

    __tablename__ = "customers"
    id: Mapped[int] = mapped_column(primary_key=True)
    orders: Mapped[list[Order]] = relationship()
    joined_order: Mapped[Order | None] = relationship(
        primaryjoin=is_latest_order, lazy="joined", viewonly=True
    )
    default_order: Mapped[Order | None] = relationship(
        primaryjoin=is_latest_order, viewonly=True
    )
    hinted_order: Mapped[Order | None] = relationship(
        primaryjoin=is_latest_order,
        viewonly=True,
        info={"bind_manager.load_strategy": "joined"},
    )
    hinted_orders: Mapped[list[Order]] = relationship(
        viewonly=True, info={"bind_manager.load_strategy": "joined"}
    )


def make_books() -> list[Book]:
    """5 books, each with its own author and publisher, 2 awards and 2 tags."""
    return [
        Book(
            id=n,
            author=Author(publisher=Publisher(), awards=[Award(), Award()]),
            tags=[Tag(), Tag()],
        )
        for n in range(1, 6)
    ]


def make_seats(book: Book) -> list[Seat]:
    """2 seats in the row of the book."""
    return [
        Seat(row=book.id, number=n, position=book.id * 10 + n, book=book)
        for n in (1, 2)
    ]


def make_shelves() -> list[Shelf]:
    """5 shelves, each with 2 boxes."""
    return [Shelf(id=n, boxes=[Box(), Box()]) for n in range(1, 6)]


def make_customers() -> list[Customer]:
    """4 customers. The latest order is the first one, is chosen by key, or misses."""
    days = {1: [9, 2, 3], 2: [5, 5], 3: [], 4: [1]}
    return [
        Customer(id=n, orders=[Order(id=n * 10 + i, day=d) for i, d in enumerate(ds)])
        for n, ds in days.items()
    ]


def is_loaded(model: object, name: str) -> bool:
    return name not in inspect(model).unloaded  # type: ignore[union-attr]


async def collect(result) -> list:
    """The models of a stream, sync or async."""
    if isinstance(result, AsyncIterator):
        return [model async for batch in result for model in batch]
    return [model for batch in result for model in batch]
