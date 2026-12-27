"""Regime path matching and static path validation.

A template's per-path writer regimes match a record path to the governing rule, and a
regime path is checked statically against the fragment structure at validation.
"""

from __future__ import annotations

import typing
from typing import Any
from urllib.parse import unquote, urldefrag, urljoin

from tai42_contract.states.errors import SchemaValidationError, TemplateValidationError
from tai42_contract.states.models import RegimeName

from tai42_kit.states.schema_walk import pointer_places
from tai42_kit.states.templates.model import StateTemplate
from tai42_kit.states.templates.parameters import is_marker

REGIMES = frozenset(typing.get_args(RegimeName))


def _pattern_prefix_matches(pattern: list[str], path: list[Any]) -> bool:
    """Whether ``pattern`` (with ``"*"`` wildcards) matches a leading run of ``path``.

    The regime is declared AT or ABOVE the fill; ``"*"`` matches one index or key.
    """
    if len(pattern) > len(path):
        return False
    return all(seg == "*" or seg == path[i] for i, seg in enumerate(pattern))


def regime_for(template: StateTemplate, relative_path: list[Any]) -> str:
    """The regime governing ``relative_path``.

    The ``regime`` of the LONGEST (most specific) declared regime path that matches it as a prefix, else
    ``"free"``.
    """
    best = "free"
    best_len = -1
    for rule in template.regimes:
        if _pattern_prefix_matches(rule.path, relative_path) and len(rule.path) > best_len:
            best = rule.regime
            best_len = len(rule.path)
    return best


# The keywords whose schemas the same value is checked against, by how they hold them.
_SAME_PLACE = ("if", "then", "else")
_SAME_PLACE_LISTS = ("allOf", "anyOf", "oneOf")
# The keywords a path is followed through: a parameter that stands for one hides what it holds.
_STRUCTURE = (
    "$ref",
    "properties",
    "patternProperties",
    "additionalProperties",
    "items",
    "dependentSchemas",
    *_SAME_PLACE_LISTS,
)


def _reference_target(fragment: dict[str, Any], reference: str) -> Any:
    """The node of ``fragment`` a ``$ref`` names, a marker on its way included; ``None`` outside the fragment."""
    root_id = fragment.get("$id", "")
    base = "" if is_marker(root_id) else urldefrag(root_id).url
    resource, place = urldefrag(urljoin(base, reference))
    if resource != base:
        return None
    if not place or place.startswith("/"):
        try:
            return pointer_places(fragment, f"#{place}", ends_at=is_marker)[-1]
        except SchemaValidationError:
            return None
    pending: list[Any] = [fragment]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if node.get("$anchor") == unquote(place):
                return node
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return None


def _same_place(fragment: dict[str, Any], node: Any) -> list[dict[str, Any]] | None:
    """Every schema a value at ``node`` is read by: ``node``, what it refers to and its branches, transitively.

    ``None`` where a parameter without a default stands for one of them, or for what one holds.
    """
    found: dict[int, dict[str, Any]] = {}
    pending = [node]
    while pending:
        at = pending.pop()
        if not isinstance(at, dict) or id(at) in found:
            continue
        if is_marker(at) or any(is_marker(at.get(keyword)) for keyword in _STRUCTURE):
            return None
        found[id(at)] = at
        if "$ref" in at:
            pending.append(_reference_target(fragment, at["$ref"]))
        pending.extend(at[keyword] for keyword in _SAME_PLACE if keyword in at)
        for keyword in _SAME_PLACE_LISTS:
            pending.extend(at.get(keyword, ()))
        pending.extend(at.get("dependentSchemas", {}).values())
    return list(found.values())


def _under_wildcard(node: dict[str, Any]) -> Any:
    """What ``node`` asks of each index or key: ``items`` / ``additionalProperties`` / an open object, or ``None``."""
    items = node.get("items")
    addl = node.get("additionalProperties")
    if isinstance(items, dict):
        return items
    if isinstance(addl, dict):
        return addl
    if addl is True or isinstance(node.get("patternProperties"), dict):
        return {}
    return None


def _under_key(node: dict[str, Any], seg: str) -> Any:
    """What ``node`` asks of the key ``seg``: a declared property / ``additionalProperties`` / an open object.

    ``None`` where it names no such key.
    """
    props = node.get("properties")
    addl = node.get("additionalProperties")
    if isinstance(props, dict) and seg in props:
        return props[seg]
    if isinstance(addl, dict):
        return addl
    if addl is True:
        return {}
    return None


def validate_regime_path(fragment: dict[str, Any], path: list[str]) -> None:
    """Walk a regime ``path`` statically over the (defaults-substituted) fragment.

    A literal key must be a declared property (or admitted by an open object), and ``"*"`` is allowed ONLY
    where the schema has ``items`` or ``additionalProperties``; a reference is followed, and a key any
    branch of an ``allOf``/``anyOf``/``oneOf`` or an ``if`` declares is declared. A no-default
    parameter marker is opaque — traversal into it accepts the remaining segments.
    """
    nodes: list[Any] = [fragment]
    for seg in path:
        if not any(isinstance(node, dict) for node in nodes):
            raise TemplateValidationError(f"regime path {path} descends past the fragment's structure at {seg!r}")
        below: list[Any] = []
        for node in nodes:
            places = _same_place(fragment, node)
            if places is None:
                return
            for place in places:
                held = _under_wildcard(place) if seg == "*" else _under_key(place, seg)
                if held is not None:
                    below.append(held)
        if not below:
            raise TemplateValidationError(
                f"regime path {path} uses '*' where the fragment has no items or additionalProperties"
                if seg == "*"
                else f"regime path segment {seg!r} in {path} is not a property of the fragment"
            )
        nodes = list({id(node): node for node in below}.values())
