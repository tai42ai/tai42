"""The schema-node walk of a state's JSON-Schema.

The walk locates every subschema and every node a ``#/…`` pointer reaches (:func:`schema_nodes`,
:func:`subschemas`, :func:`iter_refs`); :mod:`tai42_kit.states.schema_rules` holds the rules a
schema document must meet.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

import jsonschema
from jsonschema import Draft202012Validator
from referencing.jsonschema import DRAFT202012
from tai42_contract.states.errors import SchemaValidationError

from tai42_kit.utils.data.json_schema_util import json_pointer_array_index


def schema_nodes(root: dict[str, Any]) -> list[dict[str, Any]]:
    """``root``'s subschemas and every node a ``#/…`` pointer ref among them reaches, each once.

    ``root``'s subschemas (:func:`subschemas`), closed over the target of every ``#/…`` pointer
    ref among them (an absolute ref is not followed): jsonschema evaluates a pointer's target as a
    schema wherever it sits (under an unknown or a data keyword too) and follows the refs inside
    it, so the target's subschemas join the set, to a fixpoint (a node already in the set is not
    walked again, so cyclic refs end). Each pointer is resolved against ``root``; one that does
    not resolve raises :class:`SchemaValidationError`. A target outside the subschema positions —
    which ``root``'s own ``check_schema`` does not cover — is checked once as a draft 2020-12
    schema, so the walk stays linear in the schema's size and its ref count.
    """
    checked = {id(node) for node in subschemas(root)}
    seen: dict[int, dict[str, Any]] = {}

    def visit(node: Any) -> None:
        if not isinstance(node, dict) or id(node) in seen:
            return
        seen[id(node)] = node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            target = _resolve_pointer(root, ref)
            if id(target) not in seen and id(target) not in checked:
                _check_pointer_target(ref, target)
                checked.update(id(sub) for sub in subschemas(target))
            visit(target)
        for child in DRAFT202012.subresources_of(node):
            visit(child)

    visit(root)
    return list(seen.values())


def _resolve_pointer(root: dict[str, Any], ref: str) -> Any:
    """The node the ``#/…`` pointer ``ref`` names in ``root``.

    An array is indexed only by an RFC 6901 index (``0`` or digits without a leading zero), as the
    JSON Schema rules check reads it. A segment that is no such index, or a missing node, raises
    :class:`SchemaValidationError`.
    """
    node: Any = root
    for raw in unquote(ref[2:]).split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
            continue
        if isinstance(node, list):
            try:
                index = json_pointer_array_index(raw, keyword="$ref", ref=ref)
            except ValueError as exc:
                raise SchemaValidationError(str(exc)) from exc
            if index < len(node):
                node = node[index]
                continue
        raise SchemaValidationError(f"$ref {ref!r} does not resolve — {token!r} is missing")
    return node


def _check_pointer_target(ref: str, target: Any) -> None:
    """Refuse a pointer ``ref`` whose ``target`` is not a valid draft 2020-12 schema."""
    try:
        Draft202012Validator.check_schema(target)
    except jsonschema.SchemaError as exc:
        raise SchemaValidationError(
            f"$ref {ref!r} points at a node that is not a valid JSON Schema (draft 2020-12): {exc.message}"
        ) from exc


def subschemas(schema: Any):
    """Yield ``schema`` and every subschema within it, as draft 2020-12 itself locates them.

    The positions come from the ``referencing`` library's draft 2020-12 specification — the
    same view ``jsonschema`` resolves references with — so the walk never enters instance data
    (``const``, ``enum``, ``default``, ``examples``). Boolean subschemas carry no keywords and
    are skipped.
    """
    if not isinstance(schema, dict):
        return
    yield schema
    for child in DRAFT202012.subresources_of(schema):
        yield from subschemas(child)


def iter_refs(node: Any):
    """Yield the ``$ref`` string of every node of the schema document's :func:`schema_nodes`."""
    if not isinstance(node, dict):
        return
    for schema_node in schema_nodes(node):
        ref = schema_node.get("$ref")
        if isinstance(ref, str):
            yield ref


__all__ = ["iter_refs", "schema_nodes", "subschemas"]
