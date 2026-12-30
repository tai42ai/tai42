"""What a program is handed: its input and its variables narrowed to the paths it reads."""

from typing import Any

import pytest

from tai42_kit.utils.data.jq_reads import ReadSet, SourceReads, handed_variables, narrowed, narrowed_first, parse
from tai42_kit.utils.data.jq_util import run_jq_bounded

pytestmark = pytest.mark.usefixtures("empty_jq_library")

_WHOLE = SourceReads(frozenset(), whole=True)
_KEYS = SourceReads.of({"a": _WHOLE, "c": SourceReads.of({"d": _WHOLE})})


def test_an_object_is_narrowed_to_the_paths_read_in_its_own_order() -> None:
    value = {"c": {"e": 4, "d": 3}, "b": 2, "a": {"x": 1}}
    handed = narrowed(value, _KEYS)
    assert handed == {"c": {"d": 3}, "a": {"x": 1}}
    assert list(handed) == ["c", "a"]
    assert handed["a"] is value["a"]


def test_the_first_level_alone_hands_the_same_objects() -> None:
    value = {"c": {"e": 4, "d": 3}, "b": 2}
    handed = narrowed_first(value, _KEYS)
    assert handed == {"c": {"e": 4, "d": 3}}
    assert handed["c"] is value["c"]


@pytest.mark.parametrize("cut", [narrowed, narrowed_first])
def test_a_value_read_whole_or_not_a_source_or_not_an_object_is_handed_as_it_is(cut: Any) -> None:
    value = {"a": 1, "b": 2}
    assert cut(value, _WHOLE) is value
    assert cut(value, None) is value
    assert cut([1, 2], _KEYS) == [1, 2]
    assert cut(None, _KEYS) is None


def test_an_entry_on_a_read_path_that_is_no_object_is_handed_as_it_is() -> None:
    assert narrowed({"c": [1, 2]}, _KEYS) == {"c": [1, 2]}


def test_an_object_only_stepped_to_is_handed_empty() -> None:
    assert narrowed({"a": {"x": 1}}, SourceReads.of({"a": SourceReads.of({})})) == {"a": {}}


def test_every_variable_stays_bound_and_one_never_read_is_null() -> None:
    reads = ReadSet(document=None, fields={}, variables={"x": _KEYS}, fallback_reason=None)
    assert handed_variables({"x": {"a": 1, "c": {"e": 2}}, "y": {"a": 1}}, reads) == {
        "x": {"a": 1, "c": {}},
        "y": None,
    }


def test_the_variables_are_cut_by_the_cut_that_is_given() -> None:
    reads = ReadSet(document=None, fields={}, variables={"x": _KEYS}, fallback_reason=None)
    values = {"x": {"a": 1, "b": 2, "c": {"e": 2}}, "y": {"a": 1}}
    handed = handed_variables(values, reads, cut=narrowed_first)
    assert handed == {"x": {"a": 1, "c": {"e": 2}}, "y": None}
    assert handed["x"]["c"] is values["x"]["c"]


def test_a_program_the_analysis_cannot_read_is_handed_every_variable_whole() -> None:
    reads = ReadSet.whole("'label'")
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
    reads = parse(program).analyse()
    assert reads.fallback_reason is None
    handed = await run_jq_bounded(
        program, narrowed(data, reads.document), 10, variables=handed_variables(variables, reads)
    )
    assert handed == await run_jq_bounded(program, data, 10, variables=variables) == [expected]


def test_the_current_time_reads_nothing_of_the_document() -> None:
    reads = parse("{at: ((now + 3600) | todate)}").analyse()
    assert reads.document == SourceReads.of({})
