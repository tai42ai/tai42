"""Whether a state's schema can be replaced by another while the state has records.

:func:`narrowing_reasons` names every way a new schema asks more of a record than the old one
did, or loses a field the old one declared. An added optional field, an added choice value, a
loosened limit or type and a reworded description are compatible. A keyword whose effect the
comparison does not model is compatible only when it is unchanged. Two variants of a union that
declare one field with no value in common are told apart by it, also where they leave it
optional, as a tag with a default is. The comparison reads the two
schemas alone; whether the stored records fit the new one is checked against the records.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable
from typing import Any, NamedTuple
from urllib.parse import unquote, urljoin

from jsonschema import Draft202012Validator
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012
from tai42_contract.states.errors import SchemaValidationError

from tai42_kit.states.schema_walk import schema_nodes, subschemas
from tai42_kit.states.templates.trace import as_declared
from tai42_kit.utils.data.json_schema_util import SCHEMA_REFS, schema_validator

# The keywords a record is checked by; any other describes a value or names a schema and refuses nothing.
# Four are read by the keyword beside them (``if``, ``contains``), so the validator lists them nowhere.
# A record's validator is built without a format checker, so ``format`` refuses nothing either.
_ASSERTING = (frozenset(Draft202012Validator.VALIDATORS) | {"then", "else", "minContains", "maxContains"}) - {"format"}

_LOWER_LIMITS = frozenset({"minLength", "minItems", "minProperties", "minContains"})
_UPPER_LIMITS = frozenset({"maxLength", "maxItems", "maxProperties", "maxContains"})
# The inclusive and the strict keyword of each end of a number's range, and the sign that makes a tighter one greater.
_RANGE_ENDS = (("minimum", "exclusiveMinimum", 1), ("maximum", "exclusiveMaximum", -1))
# The types whose every value can be listed.
_FEW_VALUES = {"boolean": [True, False], "null": [None]}
_RANGE = frozenset({"minimum", "exclusiveMinimum", "maximum", "exclusiveMaximum"})
# What leaving a keyword out means, where that is a value of the keyword itself; a keyword at that value asks
# nothing (``_asked``).
_DEFAULTS: dict[str, Any] = {
    "minLength": 0,
    "minItems": 0,
    "minProperties": 0,
    "minContains": 1,
    "uniqueItems": False,
    "properties": {},
    "dependentSchemas": {},
    "required": [],
}
# Each refuses values on its own, so dropping one only loosens the schema.
_STANDALONE = frozenset({"pattern", "multipleOf", "uniqueItems"})

# The keywords that hold a schema a record's value is walked into.
_HOLDING = frozenset(
    {
        "$ref",
        "allOf",
        "anyOf",
        "oneOf",
        "properties",
        "items",
        "additionalProperties",
        "dependentSchemas",
    }
)

# The types a keyword has a say over; a value of any other type passes it.
_APPLIES_TO: dict[str, frozenset[str]] = {
    keyword: types
    for types, keywords in (
        (frozenset({"string"}), ("minLength", "maxLength", "pattern")),
        (
            frozenset({"number", "integer"}),
            ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"),
        ),
        (
            frozenset({"array"}),
            (
                "items",
                "prefixItems",
                "unevaluatedItems",
                "contains",
                "minContains",
                "maxContains",
                "minItems",
                "maxItems",
                "uniqueItems",
            ),
        ),
        (
            frozenset({"object"}),
            (
                "properties",
                "required",
                "additionalProperties",
                "patternProperties",
                "propertyNames",
                "unevaluatedProperties",
                "minProperties",
                "maxProperties",
                "dependentRequired",
                "dependentSchemas",
            ),
        ),
    )
    for keyword in keywords
}

_ABSENT: Any = object()
_ANYTHING: dict[str, Any] = {}


def canonical(value: Any) -> str:
    """A byte-stable form of a JSON value, equal for two values exactly when they are the same JSON."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def narrowing_reasons(old_schema: dict[str, Any], new_schema: dict[str, Any]) -> list[str]:
    """What ``new_schema`` narrows of ``old_schema``, each naming the place in the record; empty when compatible.

    A definition narrowed in several ways is told in full at the first place that uses it outside a
    choice of branches, and by its first reason at every other.

    Both are schemas :func:`~tai42_kit.states.schema_rules.validate_schema` accepts, so every
    ``$ref`` in them resolves. A renamed field is a removed one. Both are read as declared: the room a
    tracing attachment makes for the write stamp (:func:`~tai42_kit.states.templates.trace.as_declared`)
    is no part of either, and whether a stored stamp still fits is judged over the records.
    """
    try:
        old_schema, new_schema = as_declared(old_schema), as_declared(new_schema)
        comparison = _Comparison(old_schema, new_schema)
        comparison.compare(old_schema, new_schema, "$")
    except RecursionError as exc:
        raise SchemaValidationError("state schema nests too deeply to compare with the stored one") from exc
    return list(dict.fromkeys(f"{reason.path}: {reason.why}{reason.branches}" for reason in comparison.reasons))


def _asked(schema: dict[str, Any]) -> set[str]:
    """The keywords ``schema`` asks something by: the asserting ones, but one at what leaving it out means."""
    asked = schema.keys() & _ASSERTING
    if at_default := asked & _DEFAULTS.keys():
        return asked - {keyword for keyword in at_default if schema[keyword] == _DEFAULTS[keyword]}
    return asked


class _Reason(NamedTuple):
    path: str
    why: str
    # What each branch of a union refuses; left out where the reason is itself told inside another.
    branches: str = ""


class _Document:
    """A schema document: what its references reach, and what the subschemas in it accept."""

    def __init__(self, root: dict[str, Any]) -> None:
        self._base = root.get("$id", "")
        self._resolver = SCHEMA_REFS.resolver_with_root(DRAFT202012.create_resource(root))
        self._validator = schema_validator(root)
        self._targets: dict[str, Any] = {}
        # What was read of a schema, by its identity.
        self._listed: dict[int, list[Any] | None] = {}
        self._spread: dict[int, dict[str, Any]] = {}
        self._told_apart: dict[int, bool] = {}
        self.exclusive: dict[tuple[int, int], bool] = {}

    def target(self, reference: str) -> Any:
        """The subschema of this document ``reference`` reaches; ``_ABSENT`` when it reaches a meta-schema.

        Every reference of an accepted schema resolves, so one that leaves the document names a
        meta-schema, whose content is fixed.
        """
        if reference not in self._targets:
            try:
                self._targets[reference] = self._resolver.lookup(reference).contents
            except Unresolvable:
                self._targets[reference] = _ABSENT
        return self._targets[reference]

    def absolute(self, reference: str) -> str:
        return urljoin(self._base, reference)

    def resolve(self, schema: Any) -> Any:
        """What ``schema`` asks, in the one form it is compared in.

        A lone reference or single-entry ``allOf`` is what it holds, and a type beside a union is
        the type of each branch.
        """
        while isinstance(schema, dict):
            asked = _asked(schema)
            if asked == {"$ref"}:
                target = self.target(schema["$ref"])
                if target is _ABSENT:
                    break
                schema = target
            elif asked == {"allOf"} and len(schema["allOf"]) == 1:
                schema = schema["allOf"][0]
            elif asked in ({"type", "anyOf"}, {"type", "oneOf"}):
                return self._spread_type(schema, "anyOf" if "anyOf" in asked else "oneOf")
            else:
                break
        return schema

    def _spread_type(self, schema: dict[str, Any], keyword: str) -> dict[str, Any]:
        """The union in ``schema`` with its type on each branch; ``schema`` itself when a branch goes beyond it."""
        if id(schema) not in self._spread:
            names = _type_names(schema["type"])
            branches = [self.resolve(branch) for branch in schema[keyword]]
            typed = [
                {"type": schema["type"], **(_ANYTHING if branch is True else branch)}
                for branch in branches
                if branch is not False
            ]
            every = all(_type_names(branch["type"]) <= _with_integer(names) for branch in typed)
            self._spread[id(schema)] = {keyword: typed} if every else schema
        return self._spread[id(schema)]

    def accepts(self, schema: Any, value: Any) -> bool:
        return self._validator.evolve(schema=schema).is_valid(value)

    def listed_values(self, schema: Any) -> list[Any] | None:
        """The values ``schema`` names, outside which it accepts none; ``None`` when it names no such list."""
        schema = self.resolve(schema)
        if not isinstance(schema, dict):
            return None
        if id(schema) not in self._listed:
            self._listed[id(schema)] = self._read_listed_values(schema)
        return self._listed[id(schema)]

    def _read_listed_values(self, schema: dict[str, Any]) -> list[Any] | None:
        if "const" in schema:
            return [schema["const"]]
        if "enum" in schema:
            return schema["enum"]
        if _type_names(schema.get("type", [])) == {"null"}:
            return [None]
        for keyword in ("oneOf", "anyOf"):
            listed = [self.listed_values(branch) for branch in schema.get(keyword, [])]
            if listed and None not in listed:
                return list({canonical(value): value for values in listed for value in values or []}.values())
        return None

    def branches(self, schema: dict[str, Any]) -> list[Any] | None:
        """The branches of a schema that asks for nothing but one of them; ``None`` for any other schema."""
        asked = _asked(schema)
        return schema[next(iter(asked))] if asked in ({"anyOf"}, {"oneOf"}) else None

    def told_apart(self, branches: list[Any]) -> bool:
        """Whether each two of ``branches`` are exclusive."""
        if id(branches) not in self._told_apart:
            self._told_apart[id(branches)] = all(
                _exclusive(self, one, self, other) for at, one in enumerate(branches) for other in branches[at + 1 :]
            )
        return self._told_apart[id(branches)]


class _Comparison:
    """One walk over an old and a new schema in step, collecting what the new one narrows."""

    def __init__(self, old_root: dict[str, Any], new_root: dict[str, Any]) -> None:
        self.reasons: list[_Reason] = []
        self._old_document = _Document(old_root)
        self._new_document = _Document(new_root)
        # ``unevaluated*`` refuses what no keyword beside it looked at, so there a dropped keyword can narrow.
        self._reads_evaluated = any(
            node.keys() & {"unevaluatedProperties", "unevaluatedItems"} for node in schema_nodes(new_root)
        )
        # A pair of subschemas is not walked again where another reference leads to it: one found to
        # narrow keeps the place it was found at, its first reason and whether its walk was a whole one
        # (a trial's is not, and is done again outside a trial), any other is taken as compatible,
        # as is one still being walked, so a recursive schema ends. When one taken so is found to
        # narrow, the pairs that relied on it are forgotten.
        self._narrowing: dict[tuple[int, int], tuple[str, _Reason, bool]] = {}
        self._assumed: set[tuple[int, int]] = set()
        self._walking: list[tuple[int, int]] = []
        self._trials = 0
        self._relying: dict[tuple[int, int], set[tuple[int, int]]] = {}
        # Pairs are known by identity, so a schema made for one type of another is kept as long as they are.
        self._by_type: dict[int, list[dict[str, Any]]] = {}
        self._rules: dict[str, Callable[[Any, Any, str], None]] = {
            "$ref": self._reference,
            "type": self._type,
            "properties": self._properties,
            "required": self._required,
            "items": self._items,
            "additionalProperties": self._additional_properties,
            "dependentSchemas": self._dependent_schemas,
            "allOf": self._all_of,
            "anyOf": self._any_of,
            "oneOf": self._one_of,
        }

    def compare(self, old: Any, new: Any, path: str) -> None:
        """Record every way the subschema ``new`` narrows ``old`` at ``path``."""
        old, new = self._old_document.resolve(old), self._new_document.resolve(new)
        if old is False:
            return
        if new is False:
            self._narrowed(path, "no value is accepted any more")
            return
        old = _ANYTHING if old is True else old
        new = _ANYTHING if new is True else new
        pair = (id(old), id(new))
        if (found := self._narrowing.get(pair)) and (found[2] or self._trials):
            place, reason, _ = found
            self._narrowed(path + reason.path.removeprefix(place), reason.why)
            return
        if self._walking:
            self._relying.setdefault(pair, set()).add(self._walking[-1])
        if pair in self._assumed:
            return
        self._assumed.add(pair)
        self._walking.append(pair)
        before = len(self.reasons)
        self._compare_schemas(old, new, path)
        self._walking.pop()
        if len(self.reasons) > before:
            self._narrowing[pair] = (path, self.reasons[before], not self._trials)
            self._forget(pair)

    def _forget(self, pair: tuple[int, int]) -> None:
        """Take back that ``pair`` is compatible, and every answer that relied on it."""
        pending = [pair]
        while pending:
            at = pending.pop()
            self._assumed.discard(at)
            pending.extend(self._relying.pop(at, set()) - set(self._walking))

    def _compare_schemas(self, old: dict[str, Any], new: dict[str, Any], path: str) -> None:
        values = self._old_document.listed_values(old)
        if values is not None:
            self._compare_values(values, old, new, path)
            return
        if self._new_document.listed_values(new) is not None:
            self._compare_to_listed(old, new, path)
            return
        old_branches, new_branches = self._old_document.branches(old), self._new_document.branches(new)
        if new_branches is not None and "oneOf" in new and not self._new_document.told_apart(new_branches):
            self._compare_keywords(old, new, path)
        elif (
            old_branches is not None
            and new_branches is not None
            and "oneOf" in old
            and not self._old_document.told_apart(old_branches)
        ):
            self._compare_whole(old, old_branches, new, new_branches, path)
        elif old_branches is not None:
            for branch in old_branches:
                self.compare(branch, new, path)
        elif new_branches is not None:
            for one_type in self._split_by_type(old):
                self._some_branch(one_type, new_branches, path)
        else:
            self._compare_keywords(old, new, path)

    def _compare_whole(
        self, old: dict[str, Any], old_branches: list[Any], new: dict[str, Any], new_branches: list[Any], path: str
    ) -> None:
        """Compare ``old``, a ``oneOf`` whose branches are not told apart, as one branch of the union ``new``.

        A value two of its branches accept is refused by it, so it is more than its branches; where
        no branch of ``new`` takes it whole, ``new`` still takes it by taking each of them.
        """
        if any(not self._attempt(old, branch, path) for branch in new_branches):
            return
        if any(self._attempt(branch, new, path) for branch in old_branches):
            self._some_branch(old, new_branches, path)

    def _compare_to_listed(self, old: dict[str, Any], new: dict[str, Any], path: str) -> None:
        """Compare ``old``, which lists no values, with ``new``, which does."""
        if branches := self._old_document.branches(old):
            for branch in branches:
                self.compare(branch, new, path)
        elif "type" in old and _type_names(old["type"]) <= _FEW_VALUES.keys():
            values = [value for name in sorted(_type_names(old["type"])) for value in _FEW_VALUES[name]]
            self._compare_values(values, old, new, path)
        else:
            self._narrowed(path, "the accepted values are now a fixed list")

    def _split_by_type(self, schema: dict[str, Any]) -> list[dict[str, Any]]:
        """``schema`` once per type it accepts."""
        names = schema.get("type")
        if not isinstance(names, list):
            return [schema]
        if id(schema) not in self._by_type:
            self._by_type[id(schema)] = [{**schema, "type": name} for name in names]
        return self._by_type[id(schema)]

    def _compare_keywords(self, old: dict[str, Any], new: dict[str, Any], path: str) -> None:
        start = len(self.reasons)
        if "type" not in old or _type_names(old["type"]) & _APPLIES_TO["minimum"]:
            self._range(old, new, path)
        # A trial ends at its first reason, so there what a schema asks itself comes before what the
        # schemas it holds ask, which takes a walk.
        for keyword in sorted(
            _asked(old) | _asked(new), key=lambda name: (self._trials > 0 and name in _HOLDING, name)
        ):
            if self._trials and len(self.reasons) > start:
                return
            if "type" in old and _APPLIES_TO.get(keyword, _type_names(old["type"])).isdisjoint(
                _type_names(old["type"])
            ):
                continue
            missing = _DEFAULTS.get(keyword, _ABSENT)
            before, after = old.get(keyword, missing), new.get(keyword, missing)
            if keyword in _RANGE:
                continue
            if rule := self._rules.get(keyword):
                rule(before, after, path)
            elif keyword in _LOWER_LIMITS | _UPPER_LIMITS:
                self._limit(keyword, before, after, path)
            elif not (keyword in _STANDALONE and after is missing):
                self._unchanged(keyword, before, after, path)

    def _range(self, old: dict[str, Any], new: dict[str, Any], path: str) -> None:
        whole = "type" in old and _type_names(old["type"]) & _APPLIES_TO["minimum"] == {"integer"}

        def bound(value: float, strict: bool) -> tuple[float, bool]:
            # Between two integers a strict limit is the inclusive one at the next integer.
            return (math.floor(value) + 1 if strict else math.ceil(value), False) if whole else (value, strict)

        for inclusive, strict, sign in _RANGE_ENDS:
            before, after = (
                max(
                    (
                        (*bound(sign * schema[keyword], keyword == strict), keyword)
                        for keyword in (inclusive, strict)
                        if keyword in schema
                    ),
                    default=None,
                )
                for schema in (old, new)
            )
            if after is None or (before is not None and after[:2] <= before[:2]):
                continue
            limit = f"{after[2]} {new[after[2]]}"
            if before is None:
                self._narrowed(path, f"{limit} is added")
            elif before[2] == after[2]:
                self._narrowed(path, f"{after[2]} is tightened from {old[before[2]]} to {new[after[2]]}")
            else:
                self._narrowed(path, f"{before[2]} {old[before[2]]} is tightened to {limit}")

    def _attempt(self, old: Any, new: Any, path: str) -> list[_Reason]:
        """Reasons ``new`` narrows ``old``, recorded nowhere; empty when it does not."""
        start = len(self.reasons)
        self._trials += 1
        self.compare(old, new, path)
        self._trials -= 1
        found = self.reasons[start:]
        del self.reasons[start:]
        return found

    def _narrowed(self, path: str, why: str, branches: str = "") -> None:
        self.reasons.append(_Reason(path, why, branches))

    def _compare_values(self, values: list[Any], old: dict[str, Any], new: dict[str, Any], path: str) -> None:
        removed = [
            value
            for value in values
            if self._old_document.accepts(old, value) and not self._new_document.accepts(new, value)
        ]
        if removed:
            self._narrowed(path, f"accepted value(s) {json.dumps(removed, ensure_ascii=False)} removed")

    def _reference(self, old: Any, new: Any, path: str) -> None:
        before = _ABSENT if old is _ABSENT else self._old_document.target(old)
        after = _ABSENT if new is _ABSENT else self._new_document.target(new)
        if before is _ABSENT or after is _ABSENT:
            self._unchanged("$ref", old, new, path)
            return
        self.compare(before, after, path)

    def _type(self, old: Any, new: Any, path: str) -> None:
        if new is _ABSENT:
            return
        after = _type_names(new)
        if old is _ABSENT:
            self._narrowed(path, f"the type is now limited to {sorted(after)}")
            return
        if refused := _type_names(old) - _with_integer(after):
            self._narrowed(path, f"type(s) {sorted(refused)} no longer accepted")

    def _properties(self, old: dict[str, Any], new: dict[str, Any], path: str) -> None:
        removed = [name for name in old if name not in new]
        for name in removed:
            self._narrowed(f"{path}.{name}", "the field is removed")
        if removed and self._trials:
            return
        for name in old:
            if name in new:
                self.compare(old[name], new[name], f"{path}.{name}")

    def _required(self, old: list[str], new: list[str], path: str) -> None:
        for name in new:
            if name not in old:
                self._narrowed(f"{path}.{name}", "the field is now required")

    def _items(self, old: Any, new: Any, path: str) -> None:
        self._open_place("items", old, new, path, f"{path}[]")

    def _additional_properties(self, old: Any, new: Any, path: str) -> None:
        self._open_place("additionalProperties", old, new, path, f"{path}.*")

    def _dependent_schemas(self, old: dict[str, Any], new: dict[str, Any], path: str) -> None:
        for name in old.keys() | new.keys() if self._reads_evaluated else new:
            self.compare(old.get(name, True), new.get(name, True), path)

    def _open_place(self, keyword: str, old: Any, new: Any, path: str, place: str) -> None:
        """Compare a keyword whose absence accepts anything at ``place``."""
        if new is _ABSENT and self._reads_evaluated:
            self._unchanged(keyword, old, new, path)
            return
        self.compare(True if old is _ABSENT else old, True if new is _ABSENT else new, place)

    def _all_of(self, old: Any, new: Any, path: str) -> None:
        if old is _ABSENT or new is _ABSENT or len(old) != len(new):
            self._unchanged("allOf", old, new, path)
            return
        for before, after in zip(old, new, strict=True):
            self.compare(before, after, path)

    def _any_of(self, old: Any, new: Any, path: str) -> None:
        if old is _ABSENT or new is _ABSENT:
            self._unchanged("anyOf", old, new, path)
            return
        for branch in old:
            self._some_branch(branch, new, path)

    def _one_of(self, old: Any, new: Any, path: str) -> None:
        # ``oneOf`` refuses a value two branches accept, so a loosened branch is compatible only beside
        # branches that stay apart from it.
        if old is _ABSENT or new is _ABSENT or not self._new_document.told_apart(new):
            self._unchanged("oneOf", old, new, path)
            return
        for branch in old:
            self._some_branch(branch, new, path)

    def _some_branch(self, old: Any, branches: list[Any], path: str) -> None:
        """Record ``old`` as narrowed unless one of ``branches`` accepts all it did."""
        old = self._old_document.resolve(old)
        if old is False:
            return
        related = [branch for branch in branches if not _exclusive(self._old_document, old, self._new_document, branch)]
        if len(related) == 1:
            self.compare(old, related[0], path)
            return
        refused: dict[str, None] = {}
        for branch in related:
            found = self._attempt(old, branch, path)
            if not found:
                return
            refused[f"{found[0].path}: {found[0].why}"] = None
        typed = f"type(s) {sorted(_type_names(old['type']))}" if isinstance(old, dict) and "type" in old else "values"
        self._narrowed(
            path, f"no branch is compatible with the accepted {typed}", f" ({'; '.join(refused)})" if refused else ""
        )

    def _limit(self, keyword: str, old: Any, new: Any, path: str) -> None:
        if new is _ABSENT:
            return
        if old is _ABSENT:
            self._narrowed(path, f"{keyword} {new} is added")
        elif new > old if keyword in _LOWER_LIMITS else new < old:
            self._narrowed(path, f"{keyword} is tightened from {old} to {new}")

    def _unchanged(self, keyword: str, old: Any, new: Any, path: str) -> None:
        if old is _ABSENT:
            self._narrowed(path, f"{keyword} is added")
        elif new is _ABSENT:
            self._narrowed(path, f"{keyword} is removed")
        elif _effect(keyword, old, self._old_document) != _effect(keyword, new, self._new_document):
            self._narrowed(path, f"{keyword} is changed")


def _type_names(value: Any) -> set[str]:
    return {value} if isinstance(value, str) else set(value)


def _exclusive(one_document: _Document, one: Any, other_document: _Document, other: Any) -> bool:
    """Whether two schemas are kept apart: by their types, or by a field both declare with no value in common."""
    one, other = one_document.resolve(one), other_document.resolve(other)
    if one is False or other is False:
        return True
    if one is True or other is True:
        return False
    pair = (id(one), id(other))
    if pair not in one_document.exclusive:
        one_document.exclusive[pair] = _read_exclusive(one_document, one, other_document, other)
    return one_document.exclusive[pair]


def _read_exclusive(
    one_document: _Document, one: dict[str, Any], other_document: _Document, other: dict[str, Any]
) -> bool:
    if (branches := one_document.branches(one)) is not None:
        return all(_exclusive(one_document, branch, other_document, other) for branch in branches)
    if (branches := other_document.branches(other)) is not None:
        return all(_exclusive(one_document, one, other_document, branch) for branch in branches)
    if "type" not in one or "type" not in other:
        return False
    one_types, other_types = _type_names(one["type"]), _type_names(other["type"])
    if not _with_integer(one_types) & _with_integer(other_types):
        return True
    if not one_types == other_types == {"object"}:
        return False
    one_fields, other_fields = one.get("properties", {}), other.get("properties", {})
    return any(
        _no_listed_value_fits(one_document, one_fields[name], other_document, other_fields[name])
        or _no_listed_value_fits(other_document, other_fields[name], one_document, one_fields[name])
        for name in one_fields.keys() & other_fields.keys()
    )


def _no_listed_value_fits(listing: _Document, field: Any, judging: _Document, other_field: Any) -> bool:
    """Whether ``field`` lists its values and ``other_field`` accepts none of them."""
    values = listing.listed_values(field)
    return values is not None and not any(judging.accepts(other_field, value) for value in values)


def _with_integer(names: set[str]) -> set[str]:
    return names | {"integer"} if "number" in names else names


def _effect(keyword: str, value: Any, document: _Document) -> str:
    """The canonical form of what ``keyword`` asks: descriptions dropped, every schema it references included."""
    effect: dict[str, Any] = {}
    pending: list[tuple[str, Any]] = [("", {keyword: value})]
    while pending:
        name, held = pending.pop()
        if name in effect:
            continue
        effect[name] = schema = copy.deepcopy(held)
        for node in list(subschemas(schema)):
            if "$ref" in node:
                target = document.target(node["$ref"])
                named = document.absolute(node["$ref"]) if target is _ABSENT else unquote(node["$ref"])
                node["$ref"] = named
                if target is not _ABSENT:
                    pending.append((named, target))
            for dropped in node.keys() - _asked(node):
                del node[dropped]
    return canonical(effect)


__all__ = ["canonical", "narrowing_reasons"]
