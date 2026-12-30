"""What a preset over one of the platform's own tools answers in process.

Its base's body is the attempt; the answer is reduced, and the preset's output stages run on it, once the attempts
are over. So a preset answers what its base answers called directly, and what its answer is refused for runs no body
again.
"""

from __future__ import annotations

import asyncio
import functools
import threading
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from fastmcp import Client, Context
from fastmcp.exceptions import ToolError
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.types import Image
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel
from tai42_contract.errors import ErrorKind
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import ClientToolError, ToolRetryPolicy
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.tools import RunResultAnswer
from tai42_skeleton.operations.tools import run_tool as run_tool_at_the_door
from tai42_skeleton.tools.binding.in_process_run import preset_return
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.run_value import ToolResultEncodingError

from .._fakes.mcp_surface import clean_server
from .conftest import client_tool_handle, retry_policy

pytestmark = pytest.mark.usefixtures(
    "process_app_bound",
    clean_server.__name__,
    "preset_use_admitted",
    "every_preset_has_an_owner",
    "preset_manager_restored",
    "door_context",
    "as_the_platform",
)

_BASE = "answering"
_PRESET = "answering_preset"
_LONE = "a\ud83d"
_IMAGE = Image(data=b"image-bytes", format="png")
_RESULT = ToolResult(structured_content={"k": "v"})
_FAILED = CallToolResult(content=[TextContent(type="text", text="upstream down")], isError=True)

#: A policy that fires an attempt again on the failure an encoder raises of a value it cannot render.
_RETRIES_BAD_INPUT: ToolRetryPolicy = retry_policy(retryable=(ErrorKind.BAD_INPUT,))

_TEXT_K = {"type": "object", "properties": {"k": {"type": "string"}}, "required": ["k"]}


def _over(answer: Callable[[], Any], body: Callable[[list[int]], Awaitable[Any]], **preset: Any) -> Any:
    """Run ``body`` with a tool answering ``answer()`` and a preset over it served; it gets the runs of the tool."""
    runs: list[int] = []

    async def answering() -> Any:
        """Answer the case."""
        runs.append(1)
        return answer()

    return _over_tool(answering, lambda: body(runs), **preset)


def _over_tool(tool: Callable[..., Any], body: Callable[[], Awaitable[Any]], **preset: Any) -> Any:
    """Run ``body`` with the function ``tool`` and a preset over it served."""

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({"extensions_modules": ["tests.presets._ext_fixtures"]})):
            app.tools.tool(force=True, name=_BASE, retry=_RETRIES_BAD_INPUT)(tool)
            await app.preset_manager.register(_PRESET, _BASE, {}, preset.pop("extensions", []), "d", **preset)
            return await body()

    return asyncio.run(run())


async def _by_run_tool(name: str) -> Any:
    return await app.tools.run_tool(name, {})


async def _by_offloading_run_tool(name: str) -> Any:
    return await app.tools.run_tool(name, {}, offload_sync=True)


async def _by_handle(name: str) -> Any:
    return await (await client_tool_handle(name)).invoke({})


async def _by_the_mcp_edge(name: str) -> Any:
    async with Client(app._fast_mcp) as client:
        return await client.call_tool(name, {})


@pytest.mark.parametrize("call", [_by_run_tool, _by_handle], ids=["run-tool", "handle"])
@pytest.mark.parametrize("answer", [5, False, 1.5, None, "5"], ids=repr)
def test_an_answer_of_a_function_naming_no_return_type_keeps_its_type(
    answer: Any, call: Callable[[str], Awaitable[Any]]
) -> None:
    async def answering():
        """Answer the case."""
        return answer

    async def body() -> None:
        for name in (_BASE, _PRESET):
            answered = await call(name)
            assert (type(answered), answered) == (type(answer), answer)

    _over_tool(answering, body)


@pytest.mark.parametrize(
    ("call", "on_the_loop"),
    [(_by_run_tool, True), (_by_offloading_run_tool, False), (_by_handle, True), (_by_the_mcp_edge, False)],
    ids=["run-tool", "offloading-run-tool", "handle", "mcp-edge"],
)
def test_a_plain_function_runs_where_the_calls_door_runs_it(
    call: Callable[[str], Awaitable[Any]], on_the_loop: bool
) -> None:
    threads: list[int] = []

    def answering() -> None:
        """Note the thread it runs on."""
        threads.append(threading.get_ident())

    async def body() -> None:
        await app.preset_manager.register("outer", _PRESET, {}, [], "d")
        for name in (_BASE, _PRESET, f"{_PRESET}_exta", "outer"):
            threads.clear()
            await call(name)
            assert [thread == threading.get_ident() for thread in threads] == [on_the_loop], name

    _over_tool(answering, body, extensions=[["exta"]])


def test_a_plain_generators_body_runs_where_the_calls_door_runs_it() -> None:
    threads: list[int] = []

    def answering() -> Iterator[int]:
        """Note the thread each step of its body runs on."""
        for step in (1, 2):
            threads.append(threading.get_ident())
            yield step

    async def body() -> None:
        doors = [(_by_run_tool, True), (_by_offloading_run_tool, False), (_by_handle, True), (_by_the_mcp_edge, False)]
        for call, on_the_loop in doors:
            for name in (_BASE, _PRESET):
                threads.clear()
                await call(name)
                assert [thread == threading.get_ident() for thread in threads] == [on_the_loop] * 2, (call, name)

    _over_tool(answering, body)


def test_a_plain_generator_taking_the_context_runs_off_the_loop() -> None:
    threads: list[int] = []

    def answering(ctx: Context) -> Iterator[bool]:
        """Note the thread its body runs on."""
        threads.append(threading.get_ident())
        yield ctx is not None

    async def body() -> None:
        assert await _by_offloading_run_tool(_BASE) == [True]
        assert threads != [threading.get_ident()]

    _over_tool(answering, body)


def test_an_event_loop_goes_on_while_a_blocking_generator_is_read() -> None:
    released = threading.Event()
    loops: list[asyncio.AbstractEventLoop] = []

    def answering() -> Iterator[bool]:
        """Block until the loop runs what it is handed here."""
        loops[0].call_soon_threadsafe(released.set)
        yield released.wait(timeout=WAIT_TIMEOUT_S)

    async def body() -> None:
        loops.append(asyncio.get_running_loop())
        assert await _by_offloading_run_tool(_BASE) == [True]

    _over_tool(answering, body)


def test_a_partial_runs_and_a_preset_is_made_over_it() -> None:
    got: list[tuple[int, int]] = []

    def adding(a: int = 1, b: int = 2) -> int:
        """Add."""
        got.append((a, b))
        return a + b

    async def body() -> None:
        await app.preset_manager.register("fixing", _BASE, {"a": 7}, [["exta"]], "d")
        for call in (_by_run_tool, _by_offloading_run_tool, _by_handle, _by_the_mcp_edge):
            got.clear()
            for name in (_BASE, _PRESET, "fixing", "fixing_exta"):
                await call(name)
            assert got == [(1, 5), (1, 5), (7, 5), (7, 5)], call

    _over_tool(functools.partial(adding, b=5), body)


def test_a_call_a_body_makes_runs_a_plain_function_where_its_own_door_runs_it() -> None:
    threads: list[int] = []

    def answering() -> None:
        """Note the thread it runs on."""
        threads.append(threading.get_ident())

    async def body() -> None:
        @app.tools.tool(force=True)
        async def calling() -> None:
            """Call the branch from a body, by a door that does not offload."""
            await _by_run_tool(f"{_PRESET}_exta")
            await _by_handle(f"{_PRESET}_exta")

        await _by_offloading_run_tool("calling")
        assert threads == [threading.get_ident()] * 2

    _over_tool(answering, body, extensions=[["exta"]])


@pytest.mark.usefixtures("sleeps")
@pytest.mark.parametrize(
    ("answer", "path"),
    [
        (lambda: {"k": _LONE}, "$.k"),
        (lambda: {"s": SecretValue("x"), "k": _LONE}, "$.k"),
        (lambda: {"l": [_LONE]}, "$.l[0]"),
    ],
    ids=["surrogate", "surrogate-beside-a-secret", "surrogate-in-a-list"],
)
def test_an_answer_no_encoder_renders_is_refused_by_its_place_after_one_run_of_the_body(
    answer: Callable[[], Any], path: str
) -> None:
    async def body(runs: list[int]) -> None:
        for name in (_BASE, _PRESET):
            runs.clear()
            with pytest.raises(ToolResultEncodingError) as refused:
                await app.tools.run_tool(name, {})
            assert str(refused.value) == f"tool {name!r} produced a result that cannot be JSON-encoded at {path}"
            assert len(runs) == 1

    _over(answer, body)


@pytest.mark.usefixtures("sleeps")
@pytest.mark.parametrize("stage", [{"output_schema": _TEXT_K}, {"output_map": ".k"}], ids=["schema", "map"])
def test_an_answer_no_encoder_renders_is_refused_before_an_output_stage_reads_it(stage: dict[str, Any]) -> None:
    async def body(runs: list[int]) -> None:
        with pytest.raises(ToolResultEncodingError, match=r"at \$\.k$"):
            await app.tools.run_tool(_PRESET, {})
        assert len(runs) == 1

    _over(lambda: {"k": _LONE}, body, **stage)


def test_an_output_schemas_refusal_is_the_stages_words_after_one_run_of_the_body() -> None:
    async def body(runs: list[int]) -> None:
        with pytest.raises(ToolError) as refused:
            await app.tools.run_tool(_PRESET, {})
        assert str(refused.value) == (
            f"preset {_PRESET!r} output does not match its output_schema: value does not match schema at $: "
            "'z' is a required property"
        )
        assert len(runs) == 1

    _over(lambda: {"k": "v"}, body, output_schema={"type": "object", "required": ["z"]})


@pytest.mark.parametrize("call", [_by_run_tool, _by_handle], ids=["run-tool", "handle"])
def test_a_returned_generator_is_answered_as_the_list_of_its_values(call: Callable[[str], Awaitable[Any]]) -> None:
    async def body(runs: list[int]) -> None:
        for name in (_BASE, _PRESET):
            assert await call(name) == [1, 2]

    _over(lambda: (number for number in (1, 2)), body)


def test_an_output_map_answers_the_mapped_value() -> None:
    async def body(runs: list[int]) -> None:
        assert await app.tools.run_tool(_PRESET, {}) == "v"
        assert len(runs) == 1

    _over(lambda: {"k": "v"}, body, output_map=".k")


@pytest.mark.parametrize(
    "failed",
    [
        CallToolResult(content=[TextContent(type="text", text="upstream down")], isError=True),
        ToolResult(content=[TextContent(type="text", text="upstream down")], is_error=True),
    ],
    ids=["mcp-result", "tool-result"],
)
def test_a_failed_calls_answer_passes_the_output_stage_as_it_is(failed: CallToolResult | ToolResult) -> None:
    async def body(runs: list[int]) -> None:
        envelope = await app.tools.run_tool(_BASE, {})
        assert envelope["isError"] is True
        assert await app.tools.run_tool(_PRESET, {}) == envelope
        assert await (await client_tool_handle(_PRESET)).invoke({}) == envelope

    _over(lambda: failed, body, output_map="{mapped: .}", output_schema=_TEXT_K)


def test_a_secret_stays_wrapped_is_masked_for_an_agent_and_revealed_at_the_run_tool_door() -> None:
    async def body(runs: list[int]) -> None:
        answered = await app.tools.run_tool(_PRESET, {})
        assert isinstance(answered["k"], SecretValue)
        assert await (await client_tool_handle(_PRESET)).invoke({}) == {"k": "[secret]", "n": 1}
        at_the_door = await run_tool_at_the_door(_PRESET, {})
        assert at_the_door == RunResultAnswer(result={"k": "tok-x", "n": 1})

    _over(lambda: {"k": SecretValue("tok-x"), "n": 1}, body, output_schema=_TEXT_K)


@pytest.mark.parametrize(
    ("stage", "refusal"),
    [
        ({"output_map": ".k"}, "output map cannot run over a result that carries a secret"),
        (
            {"output_schema": {"type": "object", "properties": {"k": {"minLength": 9}}}},
            "output does not match its output_schema: value does not match schema at $.k: "
            "breaks the schema's 'minLength' rule: 9 (the value is not shown)",
        ),
    ],
    ids=["map", "schema"],
)
def test_a_stage_refuses_a_secret_bearing_answer_without_showing_it(stage: dict[str, Any], refusal: str) -> None:
    async def body(runs: list[int]) -> None:
        with pytest.raises(ToolError) as refused:
            await app.tools.run_tool(_PRESET, {})
        assert str(refused.value) == f"preset {_PRESET!r} {refusal}"
        with pytest.raises(ClientToolError) as handed:
            await (await client_tool_handle(_PRESET)).invoke({})
        assert str(handed.value) == str(refused.value)

    _over(lambda: {"k": SecretValue("tok-x")}, body, **stage)


def test_a_media_beside_a_secret_is_its_content_and_the_secret_stays_wrapped() -> None:
    async def body(runs: list[int]) -> None:
        direct = await app.tools.run_tool(_BASE, {})
        picture, mapping = await app.tools.run_tool(_PRESET, {})
        assert picture == direct[0]
        assert (picture["type"], picture["mimeType"]) == ("image", "image/png")
        assert isinstance(mapping["s"], SecretValue)

    _over(lambda: [_IMAGE, {"s": SecretValue("tok-x")}], body)


def test_a_mapped_answer_that_held_a_media_is_handed_as_the_mapped_value() -> None:
    async def body(runs: list[int]) -> None:
        assert await (await client_tool_handle(_PRESET)).invoke({}) == {"mime": "image/png"}

    _over(lambda: _IMAGE, body, output_map="{mime: .mimeType}")


def test_a_preset_over_a_preset_runs_the_inner_stage_first_over_one_run_of_the_body() -> None:
    async def body(runs: list[int]) -> None:
        await app.preset_manager.register("outer", _PRESET, {}, [], "d", output_map="{outer: .inner}")
        assert await app.tools.run_tool("outer", {}) == {"outer": "v"}
        assert len(runs) == 1

    _over(lambda: {"k": "v"}, body, output_map="{inner: .k}")


def test_a_branch_over_a_preset_gets_the_presets_mapped_value_over_one_run_of_the_body() -> None:
    async def body(runs: list[int]) -> None:
        assert await app.tools.run_tool(f"{_PRESET}_exta", {}) == "v|a"
        assert len(runs) == 1

    _over(lambda: {"k": "v"}, body, output_map=".k", extensions=[["exta"]])


class _Reply(BaseModel):
    """A model a tool returns."""

    k: str


async def _handed_to_an_extension(returned: Any) -> Any:
    preset = await app.tools.get_tool(_PRESET)
    assert isinstance(preset, PresetTool)
    return await preset_return(preset, returned)


@pytest.mark.parametrize(
    ("returned", "handed"),
    [
        (_Reply(k="v"), {"k": "v"}),
        ([_IMAGE, _Reply(k="v")], [_IMAGE, {"k": "v"}]),
        (_RESULT, _RESULT),
        (_FAILED, _FAILED),
    ],
    ids=["a-model", "a-media-beside-a-model", "a-tool-result", "a-failed-call"],
)
def test_a_schema_checked_return_reaches_an_extension_as_the_json_the_schema_read(returned: Any, handed: Any) -> None:
    async def body(_runs: list[int]) -> None:
        assert await _handed_to_an_extension(returned) == handed

    _over(lambda: None, body, output_schema={})


def test_a_mapped_tool_result_reaches_an_extension_as_the_mapped_value() -> None:
    async def body(_runs: list[int]) -> None:
        assert await _handed_to_an_extension(_RESULT) == {"mapped": "v"}

    _over(lambda: None, body, output_map="{mapped: .k}")


def test_a_return_no_stage_reads_reaches_an_extension_as_it_is() -> None:
    returned = {"k": (item for item in (1, 2))}

    async def body(_runs: list[int]) -> None:
        assert await _handed_to_an_extension(returned) is returned
        assert list(returned["k"]) == [1, 2]

    _over(lambda: None, body)


@pytest.mark.usefixtures("sleeps")
def test_a_branch_over_a_preset_refuses_what_no_encoder_renders_after_one_run_of_the_body() -> None:
    async def body(runs: list[int]) -> None:
        with pytest.raises(ToolResultEncodingError, match=r"at \$\.k$"):
            await app.tools.run_tool(f"{_PRESET}_exta", {})
        assert len(runs) == 1

    _over(lambda: {"k": _LONE}, body, extensions=[["exta"]])
