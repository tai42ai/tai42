"""The schema-node walk's pointer reader: the array-index form it takes and the nodes it reaches."""

from __future__ import annotations

import re

import pytest
from tai42_contract.states.errors import SchemaValidationError

from tai42_kit.states.schema_walk import pointer_places, schema_nodes


@pytest.mark.parametrize("segment", ["01", "00", "\uff11", "-1"])
def test_the_pointer_reader_takes_an_array_index_only_in_json_pointer_form(segment: str) -> None:
    # The reader that rebases a template's pointers on attach reads an index as the rules check does.
    ref = f"#/allOf/{segment}"
    with pytest.raises(
        SchemaValidationError,
        match=re.escape(f"$ref {ref!r} indexes an array with {segment!r}, which is not a JSON Pointer array index"),
    ):
        schema_nodes({"type": "object", "properties": {"x": {"$ref": ref}}, "allOf": [{}, {}]})


@pytest.mark.parametrize("segment", ["0", "1"])
def test_the_pointer_reader_follows_a_json_pointer_array_index(segment: str) -> None:
    # ``x-list`` is no subschema position, so only the pointer brings its item into the nodes.
    items: list[dict] = [{"type": "string"}, {"type": "integer"}]
    schema = {"type": "object", "properties": {"x": {"$ref": f"#/x-list/{segment}"}}, "x-list": items}
    reached = [i for i, item in enumerate(items) if any(node is item for node in schema_nodes(schema))]
    assert reached == [int(segment)]


def test_a_pointer_gives_each_value_it_passes_and_ends_at_the_one_that_stands_for_the_rest() -> None:
    inner = {"a/b": {"open": True}}
    root = {"x": [inner]}
    assert pointer_places(root, "#") == [root]
    assert pointer_places(root, "#/x/0/a~1b") == [root, [inner], inner, {"open": True}]
    ended = pointer_places(root, "#/x/0/a~1b/properties/c", ends_at=lambda value: "open" in value)
    assert ended == [root, [inner], inner, {"open": True}]
    with pytest.raises(SchemaValidationError, match="'c' is missing"):
        pointer_places(root, "#/x/0/c")
