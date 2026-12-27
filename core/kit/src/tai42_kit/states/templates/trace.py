"""The ``_trace`` property injection.

Under a tracing attachment the effective schema must admit the ``_trace`` field the
platform ``apply`` chokepoint stamps in an object an operation writes — even where
``additionalProperties: false`` would otherwise forbid it. :func:`inject_trace` adds ``_trace``
to every subschema of a fragment that validates objects, and :func:`as_declared` takes it out
again, so the comparison of two schemas reads what was declared.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, unquote

from tai42_kit.states.schema_walk import pointer_key, pointer_places, schema_nodes

# The field a traced operation stamps in the object it writes, or in each object of the list it writes.
TRACE_FIELD = "_trace"

# The five trace fields the effective schema admits on every object under a tracing
# attachment; the platform ``apply`` chokepoint stamps them. ``at`` is always present;
# ``meta``/``run``/``turn``/``inbound`` are null when the writer has none (a hook,
# schedule, api, or a builtin ``state_*`` tool supplies no meta, run, turn, or inbound).
# ``meta`` is the consumer's opaque provenance bag, stored and echoed as an object.
_TRACE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "meta": {"type": ["object", "null"]},
        "run": {"type": ["string", "null"]},
        "turn": {"type": ["string", "null"]},
        "inbound": {"type": ["string", "null"]},
        "at": {"type": "string"},
    },
}

# What an object with a stamp in it holds.
_STAMPED: dict[str, Any] = {"required": [TRACE_FIELD]}

# The keywords that constrain an object instance's properties: a subschema with no ``type``
# that carries one of them validates objects, so it admits ``_trace`` too.
_PROPERTY_KEYWORDS = (
    "properties",
    "patternProperties",
    "additionalProperties",
    "unevaluatedProperties",
    "propertyNames",
    "maxProperties",
    "minProperties",
)

# What ``re`` reads before the first item of a pattern: a global flag group (``re``'s letters), a comment group
# and, once a flag group turned verbose on, a blank and a comment with its line end.
_OPENING_RE = re.compile(r"\(\?([aiLmsux]+)\)|\(\?#[^)]*\)|[ \t\n\r\v\f]|#[^\n]*\n")

# How a pattern that would match the stamp's name goes on, after its opening, once it does not: the stamp's name
# exactly is not the key, whatever flags are on, then the pattern itself in a group, read by ``re.search``.
_STAMP_PREFIX = rf"\A(?!(?-i:{TRACE_FIELD})\Z)[\s\S]*?"
_PAST_STAMP_RE = re.compile(re.escape(_STAMP_PREFIX) + r"\(\?:([\s\S]*)\)")

# What parts the segments of a pointer that is not percent-decoded.
_POINTER_SEPARATOR_RE = re.compile(r"(/|%2[Ff])")


def inject_trace(schema: dict[str, Any]) -> dict[str, Any]:
    """A deep copy of ``schema`` in which each subschema that validates objects has room for ``_trace``.

    The stamp lands on whatever object a traced op writes, at any path under the attachment, so
    every node the schema evaluates (:func:`~tai42_kit.states.schema_walk.schema_nodes`: its
    subschemas and every ``#/…`` pointer ref's target) that can validate an object makes room for it
    (:func:`_admitting_stamp`): a ``type`` of ``"object"``, a ``type`` list holding ``"object"``, or
    no ``type`` and a property keyword. A pointer ref through a renamed key pattern follows it. A
    ``const`` or an ``enum`` that lists an object still refuses that object with a stamp in it.
    """
    return _rewritten(schema, _validates_objects, _admitting_stamp)


def as_declared(schema: dict[str, Any]) -> dict[str, Any]:
    """A deep copy of ``schema`` with the room :func:`inject_trace` made for the stamp taken out of every node.

    A pointer ref through a key pattern that gets its name back follows it.
    """
    return _rewritten(schema, _admits_stamp, _declared_node)


def _rewritten(
    schema: dict[str, Any],
    chosen: Callable[[dict[str, Any]], bool],
    rewrite: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """A deep copy of ``schema`` with each ``chosen`` node rewritten, a pointer ref following a renamed key.

    ``rewrite`` keeps the number and the order of a node's ``patternProperties``.
    """
    root = copy.deepcopy(schema)
    nodes = schema_nodes(root)
    rewritten = [(node, rewrite(node)) for node in nodes if chosen(node)]
    renamed = {
        id(node["patternProperties"]): dict(zip(node["patternProperties"], new["patternProperties"], strict=True))
        for node, new in rewritten
        if "patternProperties" in node
    }
    refs = [
        (node, _renamed_pointer(root, node["$ref"], renamed))
        for node in nodes
        if renamed and isinstance(node.get("$ref"), str) and node["$ref"].startswith("#/")
    ]
    for node, new in rewritten:
        node.clear()
        node.update(new)
    for node, ref in refs:
        node["$ref"] = ref
    return root


def _admitting_stamp(node: dict[str, Any]) -> dict[str, Any]:
    """``node``, a subschema that validates objects, with room for the stamp in each keyword that closes its keys.

    ``_trace`` joins ``properties`` (past ``additionalProperties``/``unevaluatedProperties``),
    ``propertyNames`` admits the name, no ``patternProperties`` key matches it, and neither
    ``maxProperties``, which moves into the last ``allOf`` entry, nor ``minProperties`` counts it.
    ``node`` itself is not changed.
    """
    stamped = {**node, "properties": {**node.get("properties", {}), TRACE_FIELD: copy.deepcopy(_TRACE_SCHEMA)}}
    if "patternProperties" in node:
        stamped["patternProperties"] = {_past_stamp(key): value for key, value in node["patternProperties"].items()}
    if "propertyNames" in node:
        stamped["propertyNames"] = {"anyOf": [{"const": TRACE_FIELD}, node["propertyNames"]]}
    if "maxProperties" in node:
        most = stamped.pop("maxProperties")
        counted = {"if": dict(_STAMPED), "then": {"maxProperties": most + 1}, "else": {"maxProperties": most}}
        stamped["allOf"] = [*node.get("allOf", []), counted]
    if "minProperties" in node:
        stamped["dependentSchemas"] = {
            **node.get("dependentSchemas", {}),
            TRACE_FIELD: {"minProperties": node["minProperties"] + 1},
        }
    return stamped


def _declared_node(node: dict[str, Any]) -> dict[str, Any]:
    """``node`` as :func:`_admitting_stamp` was given it: what it added taken out, a keyword that leaves empty left out.

    ``node`` itself is not changed.
    """
    declared = {**node, "properties": {name: at for name, at in node["properties"].items() if name != TRACE_FIELD}}
    emptied = {"properties"}
    if "patternProperties" in node:
        declared["patternProperties"] = {_pattern_back(key): at for key, at in node["patternProperties"].items()}
    match node.get("propertyNames"):
        case {"anyOf": [{"const": const}, names]} if const == TRACE_FIELD:
            declared["propertyNames"] = names
    if TRACE_FIELD in node.get("dependentSchemas", {}):
        declared["dependentSchemas"] = {
            name: at for name, at in node["dependentSchemas"].items() if name != TRACE_FIELD
        }
        emptied.add("dependentSchemas")
    *rest, last = node.get("allOf") or [None]
    if isinstance(last, dict) and last.keys() == {"if", "then", "else"} and last["if"] == _STAMPED:
        declared |= {"allOf": rest, **last["else"]}
        emptied.add("allOf")
    return {key: value for key, value in declared.items() if value or key not in emptied}


def _admits_stamp(node: dict[str, Any]) -> bool:
    """Whether ``node`` declares the ``_trace`` property :func:`_admitting_stamp` adds."""
    fields = node.get("properties")
    return isinstance(fields, dict) and fields.get(TRACE_FIELD) == _TRACE_SCHEMA


def _past_stamp(pattern: str) -> str:
    """``pattern`` where it does not match ``_trace``; else one that matches every other key it does."""
    try:
        if re.search(pattern, TRACE_FIELD) is None:
            return pattern
    except re.error:
        # No regex: the check of the composed schema refuses it, naming it.
        return pattern
    opening, verbose, rest = _opening(pattern)
    # A verbose comment runs to the end of its line, so the pattern's last line ends before the group closes.
    return f"{opening}{_STAMP_PREFIX}(?:{rest}{chr(10) if verbose else ''})"


def _pattern_back(pattern: str) -> str:
    """The pattern :func:`_past_stamp` was given for ``pattern``; ``pattern`` where it is none of its making."""
    opening, verbose, rest = _opening(pattern)
    made = _PAST_STAMP_RE.fullmatch(rest)
    if made is None:
        return pattern
    given = made[1]
    return opening + (given.removesuffix("\n") if verbose else given)


def _opening(pattern: str) -> tuple[str, bool, str]:
    """``pattern`` split before its first item: what ``re`` reads before it, whether verbose is on there, the rest."""
    at, verbose = 0, False
    while (item := _OPENING_RE.match(pattern, at)) and (verbose or item[0].startswith("(?")):
        verbose = verbose or "x" in (item[1] or "")
        at = item.end()
    return pattern[:at], verbose, pattern[at:]


def _renamed_pointer(root: dict[str, Any], ref: str, renamed: dict[int, dict[str, str]]) -> str:
    """The pointer ``ref`` with each key it takes from a dict of ``renamed`` (by identity) under its new name.

    Every other segment keeps its text.
    """
    parts = _POINTER_SEPARATOR_RE.split(ref[2:])
    for at, holder in enumerate(pointer_places(root, ref)[:-1]):
        if names := renamed.get(id(holder)):
            new = names[pointer_key(unquote(parts[2 * at]))]
            parts[2 * at] = quote(new.replace("~", "~0").replace("/", "~1"), safe="~")
    return "#/" + "".join(parts)


def _validates_objects(node: dict[str, Any]) -> bool:
    """Whether ``node`` can validate an object instance and constrain its properties."""
    kind = node.get("type")
    if kind is None:
        return any(key in node for key in _PROPERTY_KEYWORDS)
    return kind == "object" or (isinstance(kind, list) and "object" in kind)
