"""What a tool's input JSON schema says of one place in the tool's arguments.

:class:`ArgumentSchema` answers whether the value there is a secret, and whether validation takes it
as plain text only.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any, Final, NamedTuple

from tai42_contract.secrets import SECRET_MARK

from tai42_kit.utils.data.json_schema_util.schema_places import referenced_place

# The JSON-schema keywords that pin a concrete type. An ``Any`` / ``object`` schema carries none, and
# pydantic passes an arbitrary value (a ``SecretValue`` included) through it unchanged.
_TYPE_KEYWORDS: Final = frozenset({"type", "enum", "const"})

# The JSON-schema keywords that state something of a value's children.
_CHILD_KEYWORDS: Final = frozenset({"properties", "patternProperties", "additionalProperties", "prefixItems", "items"})


class PlaceReading(NamedTuple):
    """What a schema says of the value at one place, and all it takes to read the places below.

    ``text`` is ``True`` where validation takes plain text and refuses the wrapper, ``False`` where it
    takes the wrapper as it is, ``None`` where the schema says nothing of the place.

    ``takes_anything`` holds for every place below too. ``parts`` are the schemas that state the
    children, and ``choices`` the options beside them; what holds without a choice is one of one option.
    """

    secret: bool
    text: bool | None
    takes_anything: bool = False
    parts: tuple[Mapping[str, Any], ...] = ()
    choices: tuple[tuple[PlaceReading, ...], ...] = ()


_NOTHING_SAID: Final = PlaceReading(secret=False, text=None)
_TAKES_ANYTHING: Final = PlaceReading(secret=False, text=False, takes_anything=True)


class ArgumentSchema:
    """A tool's input JSON schema, read from the arguments down, each place from the reading of the one above.

    A schema holds together with the target of its ``$ref`` and every member of its ``allOf``: each of
    them counts, in any order, and one that types the place as text is enough. ``anyOf`` / ``oneOf``
    offer options beside it: a place is text by a choice when an option types it so and no option takes
    anything. A place any of them marks a secret is a secret.

    A ``$ref`` that resolves to nothing, or back to itself, says nothing, and never raises: the tool's
    own validation is the loud step.
    """

    def __init__(self, root: Any) -> None:
        """Read ``root``, the whole input schema every ``$ref`` resolves within."""
        self._root = root
        self._kept = {_key(reading): reading for reading in (_NOTHING_SAID, _TAKES_ANYTHING)}
        self._below: dict[tuple[int, str | int], PlaceReading] = {}
        self._marks: dict[int, bool] = {}
        self._arguments = self.at(root)

    def arguments(self) -> PlaceReading:
        """What the schema says of the arguments as a whole."""
        return self._arguments

    def at(self, schema: Any) -> PlaceReading:
        """What ``schema``, a part of the root, says of the place it stands for."""
        return _Level(self).read(schema, False)

    def below(self, above: PlaceReading, step: str | int) -> PlaceReading:
        """What the schema says one ``step`` (a key or an index) below the place it says ``above`` of.

        Values of one shape share their readings, so each step is worked out once for all of them.
        """
        if not (above.parts or above.choices):
            return _TAKES_ANYTHING if above.takes_anything else _NOTHING_SAID
        key = (id(above), step)
        if key not in self._below:
            self._below[key] = _Level(self).below(above, step)
        return self._below[key]

    def marks_a_secret(self, reading: PlaceReading) -> bool:
        """Whether the schema marks the place it says ``reading`` of, or any place below it, a secret."""
        if id(reading) not in self._marks:
            self._marks[id(reading)] = self._marks_a_secret(reading)
        return self._marks[id(reading)]

    def _marks_a_secret(self, reading: PlaceReading) -> bool:
        if reading.secret or any(self.marks_a_secret(option) for options in reading.choices for option in options):
            return True
        read: set[int] = set()
        pending = [child for part in reading.parts for child in _all_children(part)]
        while pending:
            schema = pending.pop()
            if not isinstance(schema, Mapping) or id(schema) in read:
                continue
            for part in self.holding_together(schema):
                read.add(id(part))
                if secret_mark(part):
                    return True
                pending.extend(_all_children(part))
                for keyword in ("anyOf", "oneOf"):
                    if isinstance(part.get(keyword), list):
                        pending.extend(part[keyword])
        return False

    def kept(self, reading: PlaceReading) -> PlaceReading:
        """The one object that stands for every reading equal to ``reading``, so readings compare by ``id``."""
        return self._kept.setdefault(_key(reading), reading)

    def holding_together(self, schema: Mapping[str, Any]) -> Collection[Mapping[str, Any]]:
        """``schema`` with every schema its ``$ref`` and ``allOf`` reach, each once."""
        together: dict[int, Mapping[str, Any]] = {}
        pending: list[Any] = [schema]
        while pending:
            part = pending.pop()
            if not isinstance(part, Mapping) or id(part) in together:
                continue
            together[id(part)] = part
            if isinstance(self._root, dict) and isinstance(part.get("$ref"), str):
                pending.append(referenced_place(self._root, part["$ref"]))
            if isinstance(part.get("allOf"), list):
                pending.extend(part["allOf"])
        return together.values()


class _Level:
    """One place being read: each schema and each reading of the place above once, however the schemas nest."""

    def __init__(self, schema: ArgumentSchema) -> None:
        self._schema = schema
        self._read: dict[tuple[int, bool], PlaceReading] = {}
        self._below: dict[int, PlaceReading] = {}

    def read(self, schema: Any, typed: bool) -> PlaceReading:
        """What ``schema`` says of the place.

        ``typed``: a schema this one is an option beside pins the value's type, so an option silent on
        the type is not one that takes anything.
        """
        if not isinstance(schema, Mapping):
            return _NOTHING_SAID
        key = (id(schema), typed)
        if key not in self._read:
            self._read[key] = _TAKES_ANYTHING
            together = self._schema.holding_together(schema)
            typed = typed or any(not _TYPE_KEYWORDS.isdisjoint(part) for part in together)
            choices = [
                [self.read(option, typed) for option in part[keyword]]
                for part in together
                for keyword in ("anyOf", "oneOf")
                if isinstance(part.get(keyword), list)
            ]
            self._read[key] = self._reading(
                _said(choices),
                takes_anything=not (typed or choices),
                typed=typed,
                secret=any(map(secret_mark, together)),
                parts=tuple(part for part in together if not _CHILD_KEYWORDS.isdisjoint(part)),
            )
        return self._read[key]

    def below(self, above: PlaceReading, step: str | int) -> PlaceReading:
        """What ``above``, a reading of the place above, says of this one, ``step`` below it."""
        if id(above) not in self._below:
            choices = [[self.below(option, step) for option in options] for options in above.choices]
            choices += [[self.read(child, False)] for part in above.parts for child in _children(part, step)]
            said = _said(choices)
            alone = len(said) == 1 and len(said[0]) == 1 and not above.takes_anything
            self._below[id(above)] = said[0][0] if alone else self._reading(said, takes_anything=above.takes_anything)
        return self._below[id(above)]

    def _reading(
        self,
        choices: tuple[tuple[PlaceReading, ...], ...],
        *,
        takes_anything: bool,
        typed: bool = False,
        secret: bool = False,
        parts: tuple[Mapping[str, Any], ...] = (),
    ) -> PlaceReading:
        texts = {_text_by_choice(options) for options in choices}
        text = True if typed or True in texts else False if takes_anything or False in texts else None
        secret = secret or any(option.secret for options in choices for option in options)
        return self._schema.kept(PlaceReading(secret, text, takes_anything, parts, choices))


def _key(reading: PlaceReading) -> tuple[Any, ...]:
    """What two equal readings share: their schemas and options are told apart by ``id``."""
    *said, parts, choices = reading
    return (*said, tuple(map(id, parts)), tuple(tuple(map(id, options)) for options in choices))


def secret_mark(schema: Mapping[str, Any]) -> dict[str, Any]:
    """The keywords by which ``schema`` itself marks its value a secret, each alone enough; empty where it does not."""
    return {keyword: marking for keyword, marking in SECRET_MARK.items() if schema.get(keyword) == marking}


def _said(choices: Iterable[Iterable[PlaceReading]]) -> tuple[tuple[PlaceReading, ...], ...]:
    """``choices`` with each option once, without the options and the choices that say nothing."""
    saying = (
        tuple({id(option): option for option in options if option is not _NOTHING_SAID}.values()) for options in choices
    )
    return tuple(options for options in saying if options)


def _text_by_choice(options: Iterable[PlaceReading]) -> bool | None:
    said = {option.text for option in options} - {None}
    return False not in said if said else None


def _children(schema: Mapping[str, Any], step: str | int) -> list[Any]:
    """The schemas ``schema`` itself gives the value one ``step`` down."""
    if isinstance(step, int):
        items = schema.get("items")
        for by_place in (schema.get("prefixItems"), items):
            if isinstance(by_place, list) and step < len(by_place):
                return [by_place[step]]
        return [items]
    given: list[Any] = []
    named = False
    properties, patterns = schema.get("properties"), schema.get("patternProperties")
    if isinstance(properties, Mapping) and step in properties:
        given.append(properties[step])
        named = True
    for pattern, child in patterns.items() if isinstance(patterns, Mapping) else ():
        names = _names(pattern, step)
        if names is not False:
            given.append(child)
        named = named or names is True
    return given if named else [*given, schema.get("additionalProperties")]


def _all_children(schema: Mapping[str, Any]) -> list[Any]:
    """Every schema ``schema`` itself gives a value one step down, whatever the step."""
    children = [schema.get("additionalProperties")]
    for by_name in (schema.get("properties"), schema.get("patternProperties")):
        children.extend(by_name.values() if isinstance(by_name, Mapping) else ())
    for by_place in (schema.get("prefixItems"), schema.get("items")):
        children.extend(by_place if isinstance(by_place, list) else [by_place])
    return children


def _names(pattern: str, key: str) -> bool | None:
    """Whether ``pattern`` names ``key``; ``None`` where it is written for a regex dialect not read here."""
    try:
        return re.search(pattern, key) is not None
    except re.error:
        return None


__all__ = ["ArgumentSchema", "PlaceReading", "secret_mark"]
