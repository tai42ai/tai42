"""The ``_trace`` property injection.

Under a tracing attachment the effective schema must admit the ``_trace`` field the
platform ``apply`` chokepoint stamps on every write — even where
``additionalProperties: false`` would otherwise forbid it. :func:`inject_trace` adds ``_trace``
to every subschema of a fragment that validates objects.
"""

from __future__ import annotations

import copy
from typing import Any

from tai42_skeleton.states.schema import subschemas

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
_PROPERTY_KEYWORDS = ("properties", "patternProperties", "additionalProperties", "unevaluatedProperties")


def inject_trace(schema: dict[str, Any]) -> dict[str, Any]:
    """A deep copy of ``schema`` with a ``_trace`` property added to every subschema that validates objects.

    The stamp lands on whatever object a traced op writes, at any path under the attachment, so
    every subschema draft 2020-12 locates (nested properties, array items, conditionals,
    combinators, ``$defs``) that can validate an object admits it: a ``type`` of ``"object"``,
    a ``type`` list holding ``"object"``, or no ``type`` and a property keyword.
    """
    node = copy.deepcopy(schema)
    for sub in [sub for sub in subschemas(node) if _validates_objects(sub)]:
        sub.setdefault("properties", {})["_trace"] = copy.deepcopy(_TRACE_SCHEMA)
    return node


def _validates_objects(node: dict[str, Any]) -> bool:
    """Whether ``node`` can validate an object instance and constrain its properties."""
    kind = node.get("type")
    if kind is None:
        return any(key in node for key in _PROPERTY_KEYWORDS)
    return kind == "object" or (isinstance(kind, list) and "object" in kind)
