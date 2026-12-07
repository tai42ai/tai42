"""Structural body readers that raise the byte-stable 400 before any store write.

They reject malformed schema / map / state-binding payloads; the extension readers settle the field's presence.
"""

from __future__ import annotations

from typing import Any

from pydantic import TypeAdapter
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText

from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.operations.adapter import validate_body


def read_create_extensions(present: bool, value: Any) -> Any:
    """Create's extension combos, as sent; the preset body model judges their shape.

    An absent field means no extensions; an explicit ``extensions: []`` is REJECTED (nothing to
    clear on create).
    """
    if not present:
        return []
    if value == []:
        raise BadRequestError("explicit empty 'extensions' is rejected; omit the field for no extensions")
    return value


def read_edit_extensions(present: bool, value: Any) -> Any:
    """Save-version's extension combos under the carry-forward sentinel, as sent; the preset body model judges them.

    Absent or ``null`` carries forward (``None``); ``[]`` clears.
    """
    if not present or value is None:
        return None
    return value


def _read_schema_body(field: str, value: Any) -> TemplatedText | dict[str, Any] | None:
    """The optional author-set schema body — the ``TemplatedText | dict`` union — from a request value.

    ``null`` → ``None``; a ``{content|id, kwargs}`` object → the parsed
    :class:`~tai42_contract.template.TemplatedText` (a stored schema named by id, or inline
    templated content); any other JSON object → the inline schema dict itself; anything else
    → a loud 400. A by-id resource is not fetched here — it is rendered, parsed and validated
    at the save-time dry-run bake and at the point of use.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise BadRequestError(f"'{field}' must be a JSON object (a JSON Schema) or a stored-body reference")
    return TypeAdapter(TemplatedText | dict[str, Any]).validate_python(value)


def read_output_schema(value: Any) -> TemplatedText | dict[str, Any] | None:
    """The optional author-set output schema from a request value (see :func:`_read_schema_body`)."""
    return _read_schema_body("output_schema", value)


def read_input_schema(value: Any) -> TemplatedText | dict[str, Any] | None:
    """The optional author-set input schema from a request value (see :func:`_read_schema_body`)."""
    return _read_schema_body("input_schema", value)


def _read_map(field: str, value: Any) -> TemplatedText | str | None:
    """An optional author-set jq map — the ``TemplatedText | str`` union — from a request value.

    ``null`` → ``None``; a string or an already-parsed
    :class:`~tai42_contract.template.TemplatedText` → itself; a ``{content|id, kwargs}`` object → the
    parsed :class:`~tai42_contract.template.TemplatedText`; anything else → a loud 400. The program
    is rendered and compiled at the save-time document check, not here.
    """
    if value is None or isinstance(value, str | TemplatedText):
        return value
    if not isinstance(value, dict):
        raise BadRequestError(f"'{field}' must be a jq program string or a stored-body reference")
    return validate_body(TemplatedText, value, f"'{field}'")


def read_input_map(value: Any) -> TemplatedText | str | None:
    """The optional author-set input map from a request value (see :func:`_read_map`)."""
    return _read_map("input_map", value)


def read_output_map(value: Any) -> TemplatedText | str | None:
    """The optional author-set output map from a request value (see :func:`_read_map`)."""
    return _read_map("output_map", value)


def read_state_binding(value: Any) -> StateBinding | None:
    """The optional door-layer state binding from a request value.

    ``null`` → ``None``; a binding object → the parsed :class:`StateBinding`; a malformed shape → a
    loud 400. The HTTP-edge extractor uses this so a body binding is not silently dropped before
    the op.
    """
    if value is None:
        return None
    return validate_body(StateBinding, value, "'state_binding'")
