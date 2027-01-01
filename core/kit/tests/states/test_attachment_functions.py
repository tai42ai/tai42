"""An attachment's programs as jq library functions: what each gives over the states' records."""

from collections.abc import Mapping
from typing import Any, Literal

import pytest
from tai42_contract.jq_library import FunctionText
from tai42_contract.states import StateTemplateJq
from tai42_contract.template import TemplatedText

from tai42_kit.states.template_jq import (
    STATES_VARIABLE_NAME,
    TemplateJqCompileError,
    attachment_functions,
    compile_template_jq,
)
from tai42_kit.utils.data.jq_errors import JqCompileError
from tai42_kit.utils.data.jq_library import build_library
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first


def _functions(programs: Mapping[str, str], **attachment: Any) -> list[FunctionText]:
    given: dict[str, Any] = {"state": "my-events", "template": "event-log", "path": ["a", "b c"]}
    return attachment_functions(**{**given, "declarations": {}, "parameters": {}, **attachment}, programs=programs)


async def _run(expression: str, functions: list[FunctionText], states: Mapping[str, Any], data: Any = None) -> Any:
    with pinned(build_library({}, functions)):
        return await run_jq_first(expression, data, variables={STATES_VARIABLE_NAME: states})


def test_a_program_gives_its_body_function_and_its_handle() -> None:
    declarations, parameters = {"d": "a long value"}, {"p": "é"}
    functions = _functions({"last": ".x", "first": ".y"}, declarations=declarations, parameters=parameters)
    source = "template 'event-log' on state 'my-events'"
    assert functions[:2] == [
        FunctionText(
            "tjq__my_events__event_log__program__last",
            1,
            "def tjq__my_events__event_log__program__last($params): "
            "$tjq__my_events__event_log__declarations as $declarations | "
            "$tjq__my_events__event_log__parameters as $parameters | .x\n\n;",
            source,
            values={
                "tjq__my_events__event_log__declarations": declarations,
                "tjq__my_events__event_log__parameters": parameters,
            },
        ),
        FunctionText(
            "tjq_my_events__event_log__last",
            1,
            "def tjq_my_events__event_log__last($params): "
            '$states["my-events"]["a"]["b c"] | tjq__my_events__event_log__program__last($params)\n\n;',
            source,
        ),
    ]


def test_the_body_functions_of_an_attachment_carry_the_same_two_values_and_the_handles_none() -> None:
    declarations, parameters = {"d": 1}, {"p": 2}
    functions = _functions({"last": ".x", "first": ".y"}, declarations=declarations, parameters=parameters)
    bodies, handles = functions[::2], functions[1::2]
    assert len(bodies) == 2
    for one in bodies:
        assert one.values["tjq__my_events__event_log__declarations"] is declarations
        assert one.values["tjq__my_events__event_log__parameters"] is parameters
    assert [one.values for one in handles] == [{}, {}]


async def test_two_attachments_carry_their_values_under_their_own_names() -> None:
    programs = {"n": "$declarations.d + $parameters.p"}
    functions = [
        *_functions(programs, declarations={"d": 1}, parameters={"p": 2}),
        *_functions(programs, state="other", declarations={"d": 10}, parameters={"p": 20}),
    ]
    assert not functions[0].values.keys() & functions[2].values.keys()
    called = "[tjq_my_events__event_log__n({}), tjq_other__event_log__n({})]"
    assert await _run(called, functions, {"my-events": {}, "other": {}}) == [3, 30]


def test_each_function_carries_the_templates_owner() -> None:
    assert {one.owner for one in _functions({"last": ".x"}, owner="alice")} == {"alice"}


async def test_a_handle_runs_its_program_over_the_attachments_part_with_its_values() -> None:
    functions = _functions(
        {"sum": ".n + $params.add + $declarations.d + $parameters.p"}, declarations={"d": 10}, parameters={"p": 100}
    )
    states = {"my-events": {"a": {"b c": {"n": 1}}}}
    assert await _run("[., tjq_my_events__event_log__sum({add: 1000})]", functions, states, "own") == ["own", 1111]


async def test_a_program_calls_its_siblings_of_the_same_attachment() -> None:
    programs = {"top": '"\\(tjq_base({by: 2}))" # the end', "base": ".n * $params.by"}
    functions = [*_functions(programs), *_functions(programs, state="other")]
    states = {"my-events": {"a": {"b c": {"n": 1}}}, "other": {"a": {"b c": {"n": 5}}}}
    called = "[tjq_my_events__event_log__top({}), tjq_other__event_log__top({})]"
    assert await _run(called, functions, states) == ["2", "10"]


async def test_a_program_the_reader_cannot_read_refuses_only_the_program_that_calls_it() -> None:
    functions = _functions({"open": '"open', "fine": "1"})
    assert await _run("tjq_my_events__event_log__fine({})", functions, {}) == 1


async def test_a_template_program_may_call_a_function_of_an_attachment() -> None:
    body = "tjq_my_events__event_log__n({})"
    program = StateTemplateJq(purpose="input", jq=TemplatedText(content=body))
    with pinned(build_library({}, _functions({"n": ".n"}))):
        await compile_template_jq({"p": program}, {"p": body})


@pytest.mark.parametrize("purpose", ["input", "update"])
@pytest.mark.parametrize("body", [". as $tjq_mine | $tjq_mine", '"costs $tjq_mine"', "1 # $tjq_mine"])
async def test_a_template_program_that_names_a_variable_of_the_functions_is_refused(
    purpose: Literal["input", "update"], body: str
) -> None:
    programs = {
        "fine": StateTemplateJq(purpose="input", jq=TemplatedText(content="1")),
        "p": StateTemplateJq(purpose=purpose, jq=TemplatedText(content=body), writes=[["x"]] * (purpose == "update")),
    }
    with pinned(build_library({})), pytest.raises(TemplateJqCompileError) as refused:
        await compile_template_jq(programs, {"fine": "1", "p": body})
    assert refused.value.program == "p"
    assert str(refused.value) == "jq: $tjq_mine is a library function's value; a program cannot name it"


@pytest.mark.parametrize(
    ("opening", "line"),
    [
        pytest.param("", 3, id="on-line-1"),
        pytest.param("# note\n", 4, id="after-a-comment"),
        pytest.param("\n\n", 5, id="after-blank-lines"),
    ],
)
async def test_a_fault_past_a_programs_first_line_is_told_at_the_line_and_column_typed(opening: str, line: int) -> None:
    program = f"{opening}.rows\n| map(.n)\n| sort_by($order)"
    functions = _functions({"a": program}, declarations={"k": 1}, parameters={"p": 2})
    with pinned(build_library({})), pytest.raises(JqCompileError) as raised:
        await compile_check("tjq_my_events__event_log__a({})", variables=(STATES_VARIABLE_NAME,), functions=functions)
    assert str(raised.value) == (
        "jq: error: $order is not defined at template 'event-log' on state 'my-events', "
        f"def tjq__my_events__event_log__program__a/1, line {line}, column 11\njq: 1 compile error"
    )


async def test_a_fault_on_a_programs_first_line_is_told_at_its_column_past_the_functions_head() -> None:
    functions = _functions({"a": ".n | $order"}, declarations={"k": "x" * 1000}, parameters={"p": 2})
    column = functions[0].text.index("$order") + 1
    with pinned(build_library({})), pytest.raises(JqCompileError) as raised:
        await compile_check("tjq_my_events__event_log__a({})", variables=(STATES_VARIABLE_NAME,), functions=functions)
    assert str(raised.value) == (
        "jq: error: $order is not defined at template 'event-log' on state 'my-events', "
        f"def tjq__my_events__event_log__program__a/1, line 1, column {column}\njq: 1 compile error"
    )
    assert column < 250
