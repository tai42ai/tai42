"""A ``SuspendedInteraction`` (the async-park sentinel) survives BOTH tool-dispatch
paths by TYPE — the direct FunctionTool run (``serialize_tool_result``) and the preset
(``TransformedTool``) run — never flattened to a plain dict.

If the preset path flattened it, the turn engine's type-based park recognition would
fail: the run would proceed UN-parked while the delivered question's later answer
stranded (no park entry was ever written) — a silent lost-park.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from tai42_contract.interactions import (
    RESUME_BUFFERED_MARKER_KEY,
    ResumeBuffered,
    ResumeHandedOff,
    RunEnd,
    SuspendedInteraction,
)
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import UndeclaredPauseError
from tai42_kit.interactions.park_marker import (
    read_suspended_interaction_marker,
    resume_handed_off_marker,
    suspended_interaction_marker,
)

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.run_value import ToolResultEncodingError, serialize_tool_result, tool_run_value

from .._fakes.mcp_surface import clean_server, remove_every_surface_tool
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]

_MOD = "tests.app._fixtures.suspend_tool"


def test_serialize_result_preserves_suspended_interaction():
    sentinel = SuspendedInteraction(interaction_id="i1")
    assert serialize_tool_result(sentinel) is sentinel


@pytest.mark.parametrize("signal", [ResumeBuffered(remaining_ids=["r1"]), ResumeHandedOff()])
def test_serialize_result_preserves_a_resume_with_no_end(signal):
    # The other non-terminal park signal (a resume that left sibling asks open) is kept BY TYPE too,
    # so the delivery chokepoint and the visit recognise a still-parked step, never a terminal.
    assert serialize_tool_result(signal) is signal


def test_preset_path_preserves_resume_buffered():
    # A preset (TransformedTool) over a base returning a ``ResumeBuffered`` must return it BY TYPE,
    # exactly as the direct run does — never the flattened ``{"remaining_ids": [...]}`` dict.
    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register("buffered_preset", "make_buffered", {}, [], "d")
            return await instance.app.tools.run_tool("buffered_preset", {})

    result = asyncio.run(go())
    assert isinstance(result, ResumeBuffered)
    assert result.remaining_ids == ["r1", "r2"]


def test_a_run_end_keeps_its_type_its_result_reduced_and_checked_as_any_return():
    end = RunEnd(run_delivery_id="rd-2", result={"at": datetime(2030, 1, 2, tzinfo=UTC)})
    assert tool_run_value("t", end) == RunEnd(run_delivery_id="rd-2", result={"at": "2030-01-02T00:00:00Z"})
    with pytest.raises(ToolResultEncodingError, match=r"\$\.result\.text"):
        tool_run_value("t", RunEnd(run_delivery_id="rd-2", result={"text": "a\ud800b"}))


@pytest.mark.parametrize("output_map", [None, "{mapped: .}"], ids=["plain-preset", "mapping-preset"])
def test_a_run_end_crosses_a_run_tool_and_a_preset_by_type_as_it_was_settled(output_map: str | None):
    async def go() -> tuple[Any, Any]:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register(
                "run_end_preset", "make_run_end", {}, [], "d", output_map=output_map
            )
            tools = instance.app.tools
            return await tools.run_tool("make_run_end", {}), await tools.run_tool("run_end_preset", {})

    for crossed in asyncio.run(go()):
        assert isinstance(crossed, RunEnd)
        assert crossed.run_delivery_id == "rd-2"
        assert crossed.result["n"] == 1
        assert isinstance(crossed.result["token"], SecretValue)


def test_a_run_end_reaches_an_mcp_caller_as_its_plain_result():
    async def go() -> Any:
        await remove_every_surface_tool()
        async with (
            instance.app.app_context(Manifest.model_validate(_manifest())),
            Client(instance.app.fastmcp) as client,
        ):
            return await client.call_tool("make_run_end", {})

    assert asyncio.run(go()).structured_content == {"token": "s3cret", "n": 1}


def test_serialize_result_still_serializes_plain_values():
    assert serialize_tool_result({"a": 1}) == {"a": 1}
    assert serialize_tool_result("hi") == "hi"


def _manifest() -> dict:
    return {
        "tools": [
            {
                "title": "suspend",
                "module": _MOD,
                "include": [
                    "make_suspend",
                    "make_buffered",
                    "make_run_end",
                    "make_suspend_payload",
                    "echo_payload",
                    "relay_payload",
                ],
            }
        ]
    }


def test_preset_path_preserves_suspended_interaction():
    # A preset (a TransformedTool) over an async-parking base must return the
    # SuspendedInteraction sentinel BY TYPE, exactly as the direct run does — never the
    # flattened ``{"interaction_id": ..., "expiry_at": ...}`` dict FastMCP's ToolResult
    # serialization would otherwise produce.
    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register("suspend_preset", "make_suspend", {}, [], "d")
            return await instance.app.tools.run_tool("suspend_preset", {})

    result = asyncio.run(go())
    assert isinstance(result, SuspendedInteraction)
    assert result.interaction_id == "i-preset"


_INPUT_SCHEMA = {
    "type": "object",
    "properties": {"q": {"type": "string"}},
    "required": ["q"],
}
_ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}


def test_input_schema_preset_path_preserves_suspended_interaction():
    # A preset with an authored input schema also validates its result against its
    # ``output_schema``. A suspending call's park sentinel is a SUSPEND signal, NOT the
    # tool's output: validation must NOT apply to it — the flattened
    # ``{"interaction_id": ...}`` would fail the result schema
    # (``'answer' is a required property``). The park must pass through by TYPE, exactly
    # as the plain output-schema path preserves it.
    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register(
                "suspend_input_preset",
                "make_suspend_payload",
                {},
                [],
                "d",
                output_schema=_ANSWER_SCHEMA,
                input_schema=_INPUT_SCHEMA,
            )
            return await instance.app.tools.run_tool("suspend_input_preset", {"q": "hi"})

    result = asyncio.run(go())
    assert isinstance(result, SuspendedInteraction)
    assert result.interaction_id == "i-preset"


def test_input_schema_preset_path_still_validates_non_parking_result():
    # The park exemption must not be over-broad: a NON-parking result on the input-schema
    # path is still validated against the ``output_schema``. A conforming result passes
    # through; a violating one is rejected loudly.
    async def conforming() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register(
                "echo_ok_preset",
                "echo_payload",
                {},
                [],
                "d",
                output_schema=_ANSWER_SCHEMA,
                input_schema=_INPUT_SCHEMA,
            )
            return await instance.app.tools.run_tool("echo_ok_preset", {"q": "hi"})

    assert asyncio.run(conforming()) == {"answer": "ok"}

    violating_schema = {
        "type": "object",
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"],
    }

    async def violating() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register(
                "echo_bad_preset",
                "echo_payload",
                {},
                [],
                "d",
                output_schema=violating_schema,
                input_schema=_INPUT_SCHEMA,
            )
            return await instance.app.tools.run_tool("echo_bad_preset", {"q": "hi"})

    with pytest.raises(ToolError, match=r"^preset 'echo_bad_preset' output does not match its output_schema: "):
        asyncio.run(violating())


def test_direct_path_preserves_suspended_interaction():
    # The direct FunctionTool run preserves the sentinel too — the baseline the preset
    # path must match.
    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            return await instance.app.tools.run_tool("make_suspend", {})

    result = asyncio.run(go())
    assert isinstance(result, SuspendedInteraction)
    assert result.interaction_id == "i-preset"


def test_output_schema_preset_path_preserves_suspended_interaction():
    # A preset carrying an ``output_schema`` runs output-schema validation on the tool
    # RESULT. An async ask's park sentinel is a SUSPEND signal, NOT the tool's
    # output: validation must NOT apply to it — the flattened
    # ``{"interaction_id": ...}`` would fail the wrapped answer schema
    # (``'answer' is a required property``). The park must pass through by TYPE, exactly
    # as the no-output-schema preset path preserves it.
    answer_schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
    }

    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register(
                "suspend_schema_preset", "make_suspend", {}, [], "d", output_schema=answer_schema
            )
            return await instance.app.tools.run_tool("suspend_schema_preset", {})

    result = asyncio.run(go())
    assert isinstance(result, SuspendedInteraction)
    assert result.interaction_id == "i-preset"


def _assert_park_marker(result: Any) -> None:
    assert result.is_error is False, result.content
    marker = read_suspended_interaction_marker(result.structured_content)
    assert marker is not None
    assert marker["interaction_id"] == "i-preset"


def test_output_schema_preset_park_crosses_the_mcp_edge_as_the_park_marker(
    preset_manager_restored: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Over the MCP edge a preset's park is the reserved park marker, a SUSPEND signal and not the
    # tool's output: the output-schema guard passes it and the advertised schema admits it, so the
    # caller reads the park, not a schema violation, and the run records ``parked``.
    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())

    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register(
                "suspend_schema_preset", "make_suspend", {}, [], "d", output_schema=_ANSWER_SCHEMA
            )
            async with Client(instance.app._fast_mcp) as client:
                return await client.call_tool("suspend_schema_preset", {}, raise_on_error=False)

    _assert_park_marker(asyncio.run(go()))
    assert [(t["outcome"], t["interaction_id"]) for t in runs.terminals] == [("parked", "i-preset")]


def test_input_schema_preset_park_crosses_the_mcp_edge_as_the_park_marker(preset_manager_restored: Any) -> None:
    # The input-schema routing path holds the same: its park crosses the MCP edge as the marker,
    # never validated against the preset's output schema.
    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register(
                "suspend_input_preset",
                "make_suspend_payload",
                {},
                [],
                "d",
                output_schema=_ANSWER_SCHEMA,
                input_schema=_INPUT_SCHEMA,
            )
            async with Client(instance.app._fast_mcp) as client:
                return await client.call_tool("suspend_input_preset", {"q": "hi"}, raise_on_error=False)

    _assert_park_marker(asyncio.run(go()))


def test_a_tool_declared_to_return_the_sentinel_parks_over_the_mcp_edge_as_the_park_marker() -> None:
    # ``make_suspend`` declares ``-> SuspendedInteraction``, so its declared output schema is the
    # sentinel model's; its park still crosses the MCP edge as the marker, which the advertised
    # schema admits beside the declared one.
    async def go() -> Any:
        await remove_every_surface_tool()
        async with (
            instance.app.app_context(Manifest.model_validate(_manifest())),
            Client(instance.app._fast_mcp) as client,
        ):
            return await client.call_tool("make_suspend", {}, raise_on_error=False)

    _assert_park_marker(asyncio.run(go()))


def test_a_preset_without_an_output_schema_parks_over_the_mcp_edge_as_the_park_marker(
    preset_manager_restored: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A preset with no output schema inherits its base's declared schema; its park crosses the MCP
    # edge as the marker and the run records ``parked``.
    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())

    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register("plain_suspend_preset", "make_suspend", {}, [], "d")
            async with Client(instance.app._fast_mcp) as client:
                return await client.call_tool("plain_suspend_preset", {}, raise_on_error=False)

    _assert_park_marker(asyncio.run(go()))
    assert [(t["outcome"], t["interaction_id"]) for t in runs.terminals] == [("parked", "i-preset")]


def test_output_schema_preset_path_preserves_resume_buffered(preset_manager_restored: Any) -> None:
    # A ``ResumeBuffered`` is the other non-terminal park signal: a preset carrying an
    # ``output_schema`` over a base returning one hands it back BY TYPE, never validating its
    # flattened ``{"remaining_ids": [...]}`` against the authored schema.
    async def go() -> Any:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register(
                "buffered_schema_preset", "make_buffered", {}, [], "d", output_schema=_ANSWER_SCHEMA
            )
            return await instance.app.tools.run_tool("buffered_schema_preset", {})

    result = asyncio.run(go())
    assert isinstance(result, ResumeBuffered)
    assert result.remaining_ids == ["r1", "r2"]


# Data shaped like the two park markers, returned as the RESULT of a tool that cannot pause.
_MARKER_SHAPED = [
    suspended_interaction_marker("not-a-park", None, None, interaction_ids=["not-a-park"], caller_interaction_ids=[]),
    {RESUME_BUFFERED_MARKER_KEY: {"remaining_ids": ["x"]}},
    resume_handed_off_marker(),
]


async def _register_relay_presets() -> None:
    """Register two output-schema presets over the non-pausing ``relay_payload``: plain and input-schema."""
    await instance.app.preset_manager.register(
        "relay_strict", "relay_payload", {}, [], "d", output_schema=_ANSWER_SCHEMA
    )
    await instance.app.preset_manager.register(
        "relay_strict_routed",
        "relay_payload",
        {},
        [],
        "d",
        input_schema={"type": "object"},
        output_schema=_ANSWER_SCHEMA,
    )


@pytest.mark.parametrize(
    "data", _MARKER_SHAPED, ids=["suspended-marker-shape", "resume-buffered-marker-shape", "handed-off-marker-shape"]
)
def test_marker_shaped_data_from_a_tool_that_cannot_pause_is_validated_in_process(
    data: dict[str, Any], preset_manager_restored: Any
) -> None:
    # In process a park is recognised by its type alone, so a non-pausing tool's
    # marker-shaped result is the tool's output and the preset's output schema refuses it.
    async def go() -> list[str]:
        await remove_every_surface_tool()
        refusals: list[str] = []
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await _register_relay_presets()
            for name, arguments in (("relay_strict", {"payload": data}), ("relay_strict_routed", data)):
                with pytest.raises(ToolError) as caught:
                    await instance.app.tools.run_tool(name, arguments)
                refusals.append(str(caught.value))
        return refusals

    refusals = asyncio.run(go())
    assert len(refusals) == 2
    assert all("'answer' is a required property" in text for text in refusals)


@pytest.mark.parametrize(
    "data", _MARKER_SHAPED, ids=["suspended-marker-shape", "resume-buffered-marker-shape", "handed-off-marker-shape"]
)
def test_marker_shaped_data_its_presets_schema_refuses_reads_the_schemas_refusal_over_the_mcp_edge(
    data: dict[str, Any], preset_manager_restored: Any
) -> None:
    async def go() -> list[Any]:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await _register_relay_presets()
            async with Client(instance.app._fast_mcp) as client:
                return [
                    await client.call_tool("relay_strict", {"payload": data}, raise_on_error=False),
                    await client.call_tool("relay_strict_routed", data, raise_on_error=False),
                ]

    results = asyncio.run(go())
    assert len(results) == 2
    for result in results:
        assert result.is_error is True
        [text] = result.content
        assert "'answer' is a required property" in text.text


@pytest.mark.parametrize(
    "data", _MARKER_SHAPED, ids=["suspended-marker-shape", "resume-buffered-marker-shape", "handed-off-marker-shape"]
)
def test_marker_shaped_data_from_a_tool_that_cannot_pause_is_refused_over_the_mcp_edge(
    data: dict[str, Any], preset_manager_restored: Any
) -> None:
    # On the MCP edge the marker is read off the result, and a tool that does not declare it can
    # pause is refused for returning one.
    async def go() -> list[Any]:
        await remove_every_surface_tool()
        async with instance.app.app_context(Manifest.model_validate(_manifest())):
            await instance.app.preset_manager.register("relay_open", "relay_payload", {}, [], "d")
            async with Client(instance.app._fast_mcp) as client:
                return [
                    await client.call_tool(name, {"payload": data}, raise_on_error=False)
                    for name in ("relay_payload", "relay_open")
                ]

    for name, result in zip(("relay_payload", "relay_open"), asyncio.run(go()), strict=True):
        assert result.is_error is True
        assert [block.text for block in result.content] == [str(UndeclaredPauseError(name))]
