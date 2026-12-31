"""The strategy chosen to load each relationship, and the queries it runs."""

from collections.abc import Iterator
from enum import Enum

import pytest
from sqlalchemy import Engine, ForeignKey, create_engine, event, select
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
)

from sqlalchemy_bind_manager._repository.loading import loader_options
from sqlalchemy_bind_manager.exceptions import (
    InvalidConfigError,
    UnmappedPropertyError,
)

from .relationship_models import Base, Book, is_loaded, make_books


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine("sqlite://")
    yield engine
    engine.dispose()


def read(engine: Engine, model, load) -> tuple[list, int]:
    """
    :return: the models, and the number of queries that read them
    """
    queries: list[str] = []

    def count(connection, cursor, statement, *args) -> None:
        queries.append(statement)

    event.listen(engine, "after_cursor_execute", count)
    try:
        with Session(engine) as session:
            stmt = select(model).options(*loader_options(model, load))
            return list(session.scalars(stmt).unique()), len(queries)
    finally:
        event.remove(engine, "after_cursor_execute", count)


@pytest.fixture
def library(engine) -> Engine:
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        session.add_all(make_books())
    return engine


def test_single_object_is_joined(library):
    books, queries = read(library, Book, ["author"])
    assert queries == 1
    assert all(is_loaded(book, "author") for book in books)

    books, queries = read(library, Book, ["author.publisher"])
    assert queries == 1
    assert all(is_loaded(book.author, "publisher") for book in books)


def test_collection_is_selected(library):
    books, queries = read(library, Book, ["tags"])
    assert queries == 2
    assert [len(book.tags) for book in books] == [2] * 5


def test_strategies_mix_in_a_path(library):
    books, queries = read(library, Book, ["author.awards"])
    assert queries == 2
    assert [len(book.author.awards) for book in books] == [2] * 5


def test_paths_share_a_prefix(library):
    load = ["author", "author.publisher", "author.awards", "author"]
    books, _ = read(library, Book, load)
    for book in books:
        assert is_loaded(book.author, "publisher")
        assert is_loaded(book.author, "awards")


def test_only_the_named_relationships_are_loaded(library):
    books, _ = read(library, Book, ["author"])
    assert not any(is_loaded(book, "tags") for book in books)
    assert not any(is_loaded(book.author, "publisher") for book in books)


def mapped_as(engine: Engine, lazy, info=None) -> type:
    """
    :return: a model with `one` and `many`, mapped with these values of `lazy`
        and `info`, and a row with one related row in each
    """

    class Mapping(DeclarativeBase):
        pass

    class One(Mapping):
        __tablename__ = "one"
        id: Mapped[int] = mapped_column(primary_key=True)

    class Many(Mapping):
        __tablename__ = "many"
        id: Mapped[int] = mapped_column(primary_key=True)
        parent_id: Mapped[int] = mapped_column(ForeignKey("parent.id"))

    class Parent(Mapping):
        __tablename__ = "parent"
        id: Mapped[int] = mapped_column(primary_key=True)
        one_id: Mapped[int] = mapped_column(ForeignKey("one.id"))
        one = relationship(
            One, lazy="select" if lazy in UNLOADABLE else lazy, info=info
        )
        many = relationship(Many, lazy=lazy, info=info)

    Mapping.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        session.add(One(id=1))
        session.add(Parent(id=1, one_id=1))
        session.flush()
        session.add(Many(parent_id=1))
    return Parent


UNLOADABLE = ["dynamic", "write_only"]


@pytest.mark.parametrize("name", ["one", "many"])
@pytest.mark.parametrize("lazy", ["joined", False, "selectin", "subquery"])
def test_eager_mapping_is_kept(engine, lazy, name):
    model = mapped_as(engine, lazy)
    _, queries = read(engine, model, None)
    [parent], queries_by_name = read(engine, model, [name])
    assert is_loaded(parent, name)
    assert queries_by_name == queries


@pytest.mark.parametrize("lazy", ["select", True, "raise", "raise_on_sql"])
def test_other_mappings_are_loaded(engine, lazy):
    model = mapped_as(engine, lazy)
    [parent], queries = read(engine, model, ["one"])
    assert is_loaded(parent, "one")
    assert queries == 1
    [parent], queries = read(engine, model, ["many"])
    assert is_loaded(parent, "many")
    assert queries == 2


def test_immediate_mapping_loads_through_objects_in_the_session(engine):
    """
    `immediate` takes an object found in the session as it is, and would skip
    the rest of the path.
    """

    class Mapping(DeclarativeBase):
        pass

    class Country(Mapping):
        __tablename__ = "countries"
        id: Mapped[int] = mapped_column(primary_key=True)

    class City(Mapping):
        __tablename__ = "cities"
        id: Mapped[int] = mapped_column(primary_key=True)
        country_id: Mapped[int] = mapped_column(ForeignKey("countries.id"))
        country = relationship(Country)

    class Street(Mapping):
        __tablename__ = "streets"
        id: Mapped[int] = mapped_column(primary_key=True)
        city_id: Mapped[int] = mapped_column(ForeignKey("cities.id"))
        city = relationship(City, lazy="immediate")

    Mapping.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        session.add(Street(id=1, city=City(country=Country())))

    with Session(engine) as session:
        city = session.scalars(select(City)).one()
        stmt = select(Street).options(*loader_options(Street, ["city.country"]))
        session.scalars(stmt).unique().one()
        assert is_loaded(city, "country")


@pytest.mark.parametrize("lazy", ["joined", False, "selectin", "subquery"])
def test_eager_mappings_that_return_to_a_model_in_the_path(engine, lazy):
    """
    SQLAlchemy stops eager mappings there, so that they don't load for ever:
    only naming the relationship loads it.
    """

    class Mapping(DeclarativeBase):
        pass

    class Writer(Mapping):
        __tablename__ = "writers"
        id: Mapped[int] = mapped_column(primary_key=True)
        novels = relationship("Novel", lazy=lazy, back_populates="writer")

    class Novel(Mapping):
        __tablename__ = "novels"
        id: Mapped[int] = mapped_column(primary_key=True)
        writer_id: Mapped[int] = mapped_column(ForeignKey("writers.id"))
        sequel_of_id: Mapped[int | None] = mapped_column(ForeignKey("novels.id"))
        writer = relationship(Writer, lazy=lazy, back_populates="novels")
        sequel_of = relationship("Novel", lazy=lazy, remote_side=[id])

    Mapping.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        first = Novel(id=1, writer=Writer(id=1))
        session.add(Novel(id=2, writer=Writer(id=2), sequel_of=first))

    novels, _ = read(engine, Novel, ["sequel_of", "writer.novels"])
    assert {n.id: n.sequel_of and n.sequel_of.id for n in novels} == {1: None, 2: 1}
    assert {n.id: [m.id for m in n.writer.novels] for n in novels} == {1: [1], 2: [2]}


@pytest.mark.filterwarnings("ignore:Multiple rows returned with uselist=False")
def test_single_object_without_the_foreign_key_is_selected(engine):
    """
    Several rows can match it, such as the latest order of a customer: a join
    would repeat the customer, and take the place of others in a page.
    """

    class Mapping(DeclarativeBase):
        pass

    class Order(Mapping):
        __tablename__ = "orders"
        id: Mapped[int] = mapped_column(primary_key=True)
        customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))

    class Customer(Mapping):
        __tablename__ = "customers"
        id: Mapped[int] = mapped_column(primary_key=True)
        latest = relationship(Order, uselist=False, order_by=Order.id.desc())

    Mapping.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        session.add_all([Customer(id=n) for n in (1, 2, 3)])
        session.flush()
        session.add_all([Order(customer_id=n) for n in (1, 1, 2, 2, 3)])

    with Session(engine) as session:
        options = loader_options(Customer, ["latest"])
        stmt = select(Customer).options(*options).order_by(Customer.id).limit(2)
        customers = session.scalars(stmt).unique().all()
        assert [customer.id for customer in customers] == [1, 2]
        assert all(is_loaded(customer, "latest") for customer in customers)


@pytest.mark.parametrize(
    "load", [["autor"], ["author.nope"], ["author_id"], [""], ["author."], "author"]
)
def test_unknown_names(load):
    with pytest.raises(UnmappedPropertyError):
        loader_options(Book, load)


@pytest.mark.parametrize("lazy", UNLOADABLE)
def test_unloadable(engine, lazy):
    with pytest.raises(InvalidConfigError, match="many"):
        loader_options(mapped_as(engine, lazy), ["many"])


@pytest.mark.parametrize("load", [None, []])
def test_nothing_to_load(load):
    assert loader_options(Book, load) == []


HINT = "bind_manager.load_strategy"


@pytest.mark.parametrize("lazy", ["select", "raise", "joined", "selectin", "subquery"])
@pytest.mark.parametrize("name", ["one", "many"])
@pytest.mark.parametrize("hint", ["joined", "selectin"])
def test_hint_is_followed(engine, lazy, name, hint):
    model = mapped_as(engine, lazy, {HINT: hint})
    stmt = select(model).options(*loader_options(model, [name]))
    assert (f"JOIN {name} " in str(stmt)) == (hint == "joined")

    [parent], queries = read(engine, model, [name])
    assert is_loaded(parent, name)
    if lazy in ("select", "raise"):  # the other relationship runs no query
        assert queries == (1 if hint == "joined" else 2)


# Not a StrEnum: users can have this kind too, and its str() is not the value
class Strategy(str, Enum):  # noqa: UP042
    JOINED = "joined"
    SELECTIN = "selectin"


@pytest.mark.parametrize(
    ("name", "hint", "expected"),
    [("many", Strategy.JOINED, 1), ("one", Strategy.SELECTIN, 2)],
)
def test_hint_from_an_enum(engine, name, hint, expected):
    model = mapped_as(engine, "select", {HINT: hint})
    [parent], queries = read(engine, model, [name])
    assert is_loaded(parent, name)
    assert queries == expected


def test_hint_does_not_change_plain_queries(engine):
    model = mapped_as(engine, "select", {HINT: "joined"})
    [parent], queries = read(engine, model, None)
    assert queries == 1
    assert not is_loaded(parent, "one")
    assert not is_loaded(parent, "many")


@pytest.mark.parametrize("value", ["join", "subquery", "", None, ["joined"]])
def test_invalid_hint(engine, value):
    model = mapped_as(engine, "select", {HINT: value})
    with pytest.raises(InvalidConfigError, match=r"many.*joined.*selectin"):
        loader_options(model, ["many"])
    # Queries that don't name the relationship still work
    [parent], _ = read(engine, model, None)
    assert parent.id == 1


@pytest.mark.parametrize("hint", ["joined", "selectin", "join"])
@pytest.mark.parametrize("lazy", UNLOADABLE)
def test_hint_does_not_make_a_mapping_loadable(engine, lazy, hint):
    model = mapped_as(engine, lazy, {HINT: hint})
    with pytest.raises(InvalidConfigError, match=f'lazy="{lazy}"'):
        loader_options(model, ["many"])


def test_hint_in_a_path(engine):
    class Mapping(DeclarativeBase):
        pass

    class Country(Mapping):
        __tablename__ = "countries"
        id: Mapped[int] = mapped_column(primary_key=True)

    class City(Mapping):
        __tablename__ = "cities"
        id: Mapped[int] = mapped_column(primary_key=True)
        country_id: Mapped[int] = mapped_column(ForeignKey("countries.id"))
        country = relationship(Country)

    class Street(Mapping):
        __tablename__ = "streets"
        id: Mapped[int] = mapped_column(primary_key=True)
        city_id: Mapped[int] = mapped_column(ForeignKey("cities.id"))
        city = relationship(City, info={HINT: "selectin"})

    Mapping.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        session.add(Street(id=1, city=City(country=Country())))

    [street], queries = read(engine, Street, ["city.country"])
    assert queries == 2
    assert is_loaded(street, "city")
    assert is_loaded(street.city, "country")


def test_hint_on_the_same_class(engine):
    class Mapping(DeclarativeBase):
        pass

    class Category(Mapping):
        __tablename__ = "categories"
        id: Mapped[int] = mapped_column(primary_key=True)
        parent_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
        parent = relationship("Category", remote_side=[id], info={HINT: "selectin"})

    Mapping.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        parent = None
        for n in (1, 2, 3, 4):
            parent = Category(id=n, parent=parent)
        session.add(parent)

    options = loader_options(Category, ["parent.parent"])
    with Session(engine) as session:
        stmt = select(Category).where(Category.id == 4).options(*options)
        category = session.scalars(stmt).one()
        assert "JOIN" not in str(stmt)
        assert is_loaded(category, "parent")
        assert is_loaded(category.parent, "parent")
        assert not is_loaded(category.parent.parent, "parent")
