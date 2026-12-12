"""The ``_trace`` property injection.

Under a tracing attachment the effective schema must admit the ``_trace`` field the
platform ``apply`` chokepoint stamps on every write — even where
``additionalProperties: false`` would otherwise forbid it. :func:`inject_trace` adds ``_trace``
to every subschema of a fragment that validates objects.
"""

from __future__ import annotations

import copy
from typing import Any

from tai42_skeleton.states.schema import schema_nodes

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

# The keywords that constrain an object instance's properties: a subschema with no ``type``
# that carries one of them validates objects, so it admits ``_trace`` too.
_PROPERTY_KEYWORDS = (
    "properties",
    "patternProperties",
    "additionalProperties",
    "unevaluatedProperties",
    "propertyNames",
    "maxProperties",
)


def inject_trace(schema: dict[str, Any]) -> dict[str, Any]:
    """A deep copy of ``schema`` in which every subschema that validates objects admits ``_trace``.

    The stamp lands on whatever object a traced op writes, at any path under the attachment, so
    every node the schema evaluates (:func:`~tai42_skeleton.states.schema.schema_nodes`: its
    subschemas and every ``#/…`` pointer ref's target) that can validate an object admits it: a
    ``type`` of ``"object"``, a ``type`` list holding ``"object"``, or no ``type`` and a property
    keyword. Each keyword that closes an object's keys makes room for the stamp: ``_trace`` joins
    ``properties`` (past ``additionalProperties``/``unevaluatedProperties``), ``propertyNames``
    admits the name, and ``maxProperties`` counts it.
    """
    node = copy.deepcopy(schema)
    for sub in [sub for sub in schema_nodes(node) if _validates_objects(sub)]:
        sub.setdefault("properties", {})["_trace"] = copy.deepcopy(_TRACE_SCHEMA)
        if "propertyNames" in sub:
            sub["propertyNames"] = {"anyOf": [{"const": "_trace"}, sub["propertyNames"]]}
        if "maxProperties" in sub:
            sub["maxProperties"] += 1
    return node


def _validates_objects(node: dict[str, Any]) -> bool:
    """Whether ``node`` can validate an object instance and constrain its properties."""
    kind = node.get("type")
    if kind is None:
        return any(key in node for key in _PROPERTY_KEYWORDS)
    return kind == "object" or (isinstance(kind, list) and "object" in kind)
