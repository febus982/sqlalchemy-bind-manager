#  Copyright (c) 2024 Federico Busetti <729029+febus982@users.noreply.github.com>
#
#  Permission is hereby granted, free of charge, to any person obtaining a
#  copy of this software and associated documentation files (the "Software"),
#  to deal in the Software without restriction, including without limitation
#  the rights to use, copy, modify, merge, publish, distribute, sublicense,
#  and/or sell copies of the Software, and to permit persons to whom the
#  Software is furnished to do so, subject to the following conditions:
#
#  The above copyright notice and this permission notice shall be included in
#  all copies or substantial portions of the Software.
#
#  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
#  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
#  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
#  THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
#  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
#  FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
#  DEALINGS IN THE SOFTWARE.

from collections.abc import Iterable
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.orm import Load, RelationshipProperty
from sqlalchemy.orm.interfaces import ORMOption

from ..exceptions import InvalidConfigError, UnmappedPropertyError

# The values of `lazy` that load the relationship with its model. `False` is
# another way to write "joined". "immediate" is left out: it takes an object found
# in the session as it is, without loading the rest of the path.
EAGER_MAPPINGS = {"joined", False, "selectin", "subquery"}

# The values of `lazy` whose relationships SQLAlchemy can't load with their model
UNLOADABLE_MAPPINGS = {"dynamic", "write_only"}


def loader_options(model: type[Any], load: Iterable[str] | None) -> list[ORMOption]:
    """
    Chooses how to load each relationship: as the mapping says, if it loads
    it eagerly, otherwise joining single objects and selecting collections
    with one more query.

    :param model: the mapped class the query returns
    :param load: names of relationships, or paths such as `author.publisher`
    :return: the options to add to the query
    :raises UnmappedPropertyError: if a name is not a relationship
    :raises InvalidConfigError: if a relationship can't be loaded eagerly
    """
    return [_path_option(model, path) for path in load or ()]


def _path_option(model: type[Any], path: str) -> Load:
    option = Load(model)
    entity: Any = model
    for name in path.split("."):
        relationship = _relationship(entity, name, path)
        attribute = getattr(entity, name)
        if relationship.lazy in EAGER_MAPPINGS:
            option = option.defaultload(attribute)
        elif relationship.uselist:
            option = option.selectinload(attribute)
        else:
            option = option.joinedload(attribute)
        entity = relationship.entity.entity
    return option


def _relationship(entity: Any, name: str, path: str) -> RelationshipProperty[Any]:
    mapper = inspect(entity).mapper
    if name not in mapper.relationships:
        raise UnmappedPropertyError(
            f"Can't load `{path}`: `{name}` is not a relationship"
            f" of model `{mapper.class_}`"
        )
    relationship: RelationshipProperty[Any] = mapper.relationships[name]
    if relationship.lazy in UNLOADABLE_MAPPINGS:
        raise InvalidConfigError(
            f"Can't load `{path}`: `{name}` is mapped as"
            f' `lazy="{relationship.lazy}"` in model `{mapper.class_}`,'
            " which can't be loaded with its model. Query it in a custom"
            " repository method."
        )
    return relationship
