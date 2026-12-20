"""The ``_trace`` injection: which subschemas of a fragment it widens and which it leaves untouched."""

from __future__ import annotations

import pytest

from tai42_kit.states.templates.trace import inject_trace


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": ["string", "null"]},
        {"enum": [1, 2]},
        {"type": "array", "items": {"type": "integer"}},
    ],
)
def test_inject_trace_leaves_schemas_that_validate_no_object_untouched(schema: dict) -> None:
    assert inject_trace(schema) == schema


def test_inject_trace_widens_an_object_type_list_and_an_untyped_property_constraint() -> None:
    widened = inject_trace(
        {"type": ["object", "null"], "properties": {"inner": {"additionalProperties": False}}},
    )
    assert "_trace" in widened["properties"]
    assert "_trace" in widened["properties"]["inner"]["properties"]
    assert "_trace" not in widened["properties"]["_trace"]["properties"]
