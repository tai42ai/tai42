"""What a program is handed: its input and its variables narrowed to the keys it reads."""

from typing import Any

import pytest

from tai42_kit.utils.data.jq_reads import DocumentTyping, ReadSet, SourceReads, handed_variables, narrowed, parse
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.schema_fields import FieldDecl, declared_field, schema_fields
from tai42_kit.utils.data.jq_util import run_jq_bounded

_KEYS = SourceReads(frozenset({"a", "c"}), whole=False)


def test_an_object_is_narrowed_to_the_keys_read_in_its_own_order() -> None:
    assert list(narrowed({"c": 3, "b": 2, "a": 1}, _KEYS).items()) == [("c", 3), ("a", 1)]


def test_a_value_read_whole_or_not_a_source_or_not_an_object_is_handed_as_it_is() -> None:
    value = {"a": 1, "b": 2}
    assert narrowed(value, SourceReads(frozenset(), whole=True)) is value
    assert narrowed(value, None) is value
    assert narrowed([1, 2], _KEYS) == [1, 2]
    assert narrowed(None, _KEYS) is None


def test_every_variable_stays_bound_and_one_never_read_is_null() -> None:
    reads = ReadSet(document=None, fields={}, variables={"x": _KEYS}, fallback_reason=None)
    assert handed_variables({"x": {"a": 1, "b": 2}, "y": {"a": 1}}, reads) == {"x": {"a": 1}, "y": None}


def test_a_program_the_analysis_cannot_read_is_handed_every_variable_whole() -> None:
    reads = ReadSet.whole("'label'", document=True, fields=())
    values = {"x": {"a": 1, "b": 2}, "y": [1]}
    assert handed_variables(values, reads) == values


@pytest.mark.parametrize(
    ("program", "data", "expected"),
    [
        pytest.param("[.rows[] | .id]? // $parameters", {"other": 1}, {"p": 1}, id="optional-left-side"),
        pytest.param(
            "reduce .items[] as $i ({}; $i.rows[]? | {b: .}) | if . == null then $parameters else . end",
            {"items": [{}]},
            {"p": 1},
            id="fold-whose-update-gives-no-output",
        ),
        pytest.param(
            '. as $d | (.items[] | $d.e) // (select(($d.e | type) == "string") | .f)',
            {"items": [], "e": "text", "f": "fallback"},
            "fallback",
            id="left-side-over-an-empty-list",
        ),
    ],
)
async def test_a_program_handed_what_it_reads_runs_as_on_the_whole_data(
    program: str, data: dict[str, Any], expected: object
) -> None:
    variables = {"parameters": {"p": 1}}
    reads = parse(program).analyse(DocumentTyping()).reads
    assert reads.fallback_reason is None
    handed = await run_jq_bounded(
        program, narrowed(data, reads.document), 10, variables=handed_variables(variables, reads)
    )
    assert handed == await run_jq_bounded(program, data, 10, variables=variables) == [expected]


def test_the_current_time_reads_nothing_of_the_document() -> None:
    reads = parse("{at: ((now + 3600) | todate)}").analyse(DocumentTyping()).reads
    assert reads.document == SourceReads(frozenset(), whole=False)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        pytest.param(("a", ElementStep(), "k"), FieldDecl("string", None), id="a-field-of-an-element"),
        pytest.param(("a", ElementStep(), ElementStep(), "k"), None, id="a-field-of-a-value-of-an-element"),
        pytest.param(
            ("a", ElementStep(), "b", ElementStep(), "k"), FieldDecl("number", None), id="a-field-of-a-nested-element"
        ),
    ],
)
def test_one_element_step_below_a_declared_array_keeps_its_type(
    path: tuple[PathSegment, ...], expected: FieldDecl | None
) -> None:
    nested = {"type": "array", "items": {"type": "object", "properties": {"k": {"type": "number"}}}}
    element = {"type": "object", "properties": {"k": {"type": "string"}, "b": nested}}
    fields = schema_fields({"type": "object", "properties": {"a": {"type": "array", "items": element}}})
    assert declared_field(fields, path) == expected
