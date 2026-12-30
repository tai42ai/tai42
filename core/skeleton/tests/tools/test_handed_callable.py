"""An extension is handed the finished return of its tool, an iterator as the list of its items."""

from __future__ import annotations

import asyncio
import functools
import inspect
from typing import Any

import pytest
from fastmcp import FastMCP
from tai42_contract.tools import FailureState, failure_state, failure_state_scope, note_failure_state, raised_state
from tai42_kit.utils.lc import resolved_type_hints
from tests.tools._handed_returns import COROUTINE_FUNCTIONS, FAILURES, OBJECTS, RETURNS

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.handed_callable import handed_callable
from tai42_skeleton.tools.binding.in_process_run import in_process_body
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.function_tool import function_tool_running
from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures("process_app_bound", clean_server.__name__, "door_context", "as_the_platform")

_MONITOR = "tai42_skeleton.extensions.builtin.monitor"
_READ_ONCE = ["yielding", "yielding_async", "mapping", "mapping_async"]
_AWAITABLE = ["coroutine_of_a_list", "coroutine_of_a_map", "async_generator"]


@pytest.fixture(autouse=True)
def _nothing_handed_yet() -> None:
    for handed in (RETURNS, FAILURES, COROUTINE_FUNCTIONS):
        handed.clear()


def _answer(tool: str, *combo: str, **arguments: Any) -> Any:
    """The answer of ``tool``'s branch under ``combo``, run by name."""
    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tests.tools._handed_callable_extensions", "tests.presets._ext_fixtures", _MONITOR],
            "tools": [
                {
                    "title": "read_once",
                    "module": "tests.tools._handed_callable_fixtures",
                    "include": [tool],
                    "extensions": {tool: [list(combo)]},
                }
            ],
        }
    )

    async def run() -> Any:
        async with app.app_context(manifest):
            return await app.tools.run_tool("_".join((tool, *combo)), arguments)

    return asyncio.run(run())


@pytest.mark.parametrize("combo", [("keeps",), ("keeps", "exta")], ids=["alone", "under_another"])
@pytest.mark.parametrize("tool", [*_READ_ONCE, *_AWAITABLE])
def test_a_return_is_handed_finished(tool: str, combo: tuple[str, ...]) -> None:
    assert _answer(tool, *combo) == [0, 1, 2]
    assert RETURNS == [[0, 1, 2]]


def test_an_extension_with_settings_is_handed_the_list() -> None:
    assert _answer("yielding", "keeps_as_set") == [0, 1, 2]
    assert RETURNS == [[0, 1, 2]]


@pytest.mark.parametrize("tool", _AWAITABLE)
def test_monitor_answers_a_plain_function_that_returns_an_awaitable(tool: str) -> None:
    assert _answer(tool, "monitor") == [0, 1, 2]


def test_a_failure_while_yielding_is_met_by_the_extension() -> None:
    with pytest.raises(ValueError, match="upstream broke"):
        _answer("failing_partway", "keeps")

    assert [str(failure) for failure in FAILURES] == ["upstream broke"]
    assert RETURNS == []


def test_a_body_that_yields_runs_inside_the_extensions_call() -> None:
    assert _answer("yielding_its_caller", "keeps") == ["keeps"]


def test_an_iterator_another_extension_returns_is_handed_as_its_list() -> None:
    assert _answer("kept_object", "iterates", "keeps", name="list") == [0, 1, 2]
    assert RETURNS == [[0, 1, 2]]


@pytest.mark.parametrize(("tool", "is_coroutine"), [("kept_object", False), ("kept_object_async", True)])
@pytest.mark.parametrize("name", OBJECTS)
def test_any_other_return_is_handed_as_it_is(tool: str, is_coroutine: bool, name: str) -> None:
    _answer(tool, "keeps", name=name)

    assert COROUTINE_FUNCTIONS[tool] is is_coroutine
    assert len(RETURNS) == 1
    assert RETURNS[0] is OBJECTS[name]


def _times(number: int, factor: int) -> dict[str, int]:
    return {"number": number * factor}


def test_a_partial_is_handed_with_the_types_of_its_parameters() -> None:
    handed = handed_callable(functools.partial(_times, factor=2))

    assert resolved_type_hints(handed) == {"number": int, "factor": int, "return": dict[str, int]}


def _with_an_unannotated_parameter(number: int, label="x"):
    return {"number": number, "label": label}


def test_an_unannotated_parameter_is_handed_without_a_type() -> None:
    assert resolved_type_hints(handed_callable(_with_an_unannotated_parameter)) == {"number": int}


class _Unresolved:
    """An object whose attribute bears its parameter's name, one of whose hints names nothing."""

    number: str

    async def __call__(self, number: int, other: _Nothing) -> None: ...  # noqa: F821  # pyright: ignore[reportUndefinedVariable]


def test_an_object_is_handed_as_its_call_is_written_where_a_hint_does_not_resolve() -> None:
    handed = handed_callable(_Unresolved())

    assert handed.__annotations__ == {"number": "int", "other": "_Nothing", "return": "None"}
    assert inspect.iscoroutinefunction(handed)


def _with_an_unresolved_hint(number: int, other: _Nothing) -> None: ...  # noqa: F821  # pyright: ignore[reportUndefinedVariable]


@pytest.mark.parametrize(("tool", "hint"), [(_times, int), (_with_an_unresolved_hint, "int")])
def test_a_hint_an_extension_writes_reaches_neither_the_tool_nor_another_extension(tool: Any, hint: Any) -> None:
    handed_callable(tool).__annotations__["number"] = str

    assert tool.__annotations__["number"] == "int"
    assert handed_callable(tool).__annotations__["number"] == hint


class _Decorated:
    """An object that presents the function it wraps."""

    def __init__(self, func: Any) -> None:
        functools.update_wrapper(self, func)
        self._func = func

    def __call__(self, **arguments: Any) -> Any:
        return self._func(**arguments)


def test_an_object_that_wraps_a_function_is_handed_with_the_types_of_that_function() -> None:
    handed = handed_callable(_Decorated(_times))

    assert handed.__annotations__ == {"number": int, "factor": int, "return": dict[str, int]}


def _refused(state: FailureState) -> None:
    note_failure_state(state)
    raise RuntimeError("it broke")


async def _refused_async(state: FailureState) -> None:
    _refused(state)


@pytest.mark.parametrize("tool", [_refused, _refused_async])
@pytest.mark.parametrize(
    ("noted", "known"),
    [
        (FailureState.NEVER_REACHED, FailureState.NOT_KNOWN),
        (FailureState.NOT_KNOWN, FailureState.NOT_KNOWN),
        (FailureState.RAN, FailureState.RAN),
    ],
)
async def test_a_tool_never_reached_by_its_extension_leaves_the_extension_s_call_not_known(
    tool: Any, noted: FailureState, known: FailureState
) -> None:
    async def extension() -> None:
        returned = handed_callable(tool)(noted)
        if inspect.isawaitable(returned):
            await returned

    with failure_state_scope():
        with pytest.raises(RuntimeError, match="it broke"):
            await extension()
        assert failure_state() is known


async def test_a_tool_whose_arguments_are_refused_leaves_the_extension_s_call_run() -> None:
    body = in_process_body("_times", function_tool_running(_times), FastMCP("test"))

    async def tool() -> Any:
        return await body({"number": "one", "factor": 2})

    with failure_state_scope():
        with pytest.raises(ToolArgumentsRefusedError) as refused:
            await handed_callable(tool)()
        assert (failure_state(), raised_state(refused.value)) == (None, FailureState.RAN)
