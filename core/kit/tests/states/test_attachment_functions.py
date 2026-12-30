"""An attachment's programs as jq library functions: what each gives over the states' records."""

from collections.abc import Mapping
from typing import Any

import pytest
from tai42_contract.jq_library import FunctionText
from tai42_contract.states import StateTemplateJq
from tai42_contract.template import TemplatedText

from tai42_kit.states.template_jq import STATES_VARIABLE_NAME, attachment_functions, compile_template_jq
from tai42_kit.utils.data.jq_errors import JqCompileError
from tai42_kit.utils.data.jq_library import build_library, pinned
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first


def _functions(programs: Mapping[str, str], **attachment: Any) -> list[FunctionText]:
    given: dict[str, Any] = {"state": "my-events", "template": "event-log", "path": ["a", "b c"]}
    return attachment_functions(**{**given, "declarations": {}, "parameters": {}, **attachment}, programs=programs)


async def _run(expression: str, functions: list[FunctionText], states: Mapping[str, Any], data: Any = None) -> Any:
    with pinned(build_library({}, functions)):
        return await run_jq_first(expression, data, variables={STATES_VARIABLE_NAME: states})


def test_a_program_gives_its_body_function_and_its_handle() -> None:
    functions = _functions({"last": ".x"}, declarations={"d": 1}, parameters={"p": "é"})
    source = "template 'event-log' on state 'my-events'"
    assert functions == [
        FunctionText(
            "tjq__my_events__event_log__program__last",
            1,
            "def tjq__my_events__event_log__program__last($params): "
            '{"d": 1} as $declarations | {"p": "\\u00e9"} as $parameters | .x\n\n;',
            source,
        ),
        FunctionText(
            "tjq_my_events__event_log__last",
            1,
            "def tjq_my_events__event_log__last($params): "
            '$states["my-events"]["a"]["b c"] | tjq__my_events__event_log__program__last($params)\n\n;',
            source,
        ),
    ]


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
