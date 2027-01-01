"""The preset bind kernel's input map and output stage.

An input map reshapes the caller's validated object into the base tool's arguments (reading the
stored fixed kwargs as ``$fixed``) and never overrides a fixed value; the output stage maps and
then validates the base's result, refusing loudly with text that never quotes a secret.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

import mcp.types
import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.tools import Tool
from fastmcp.utilities.types import Image
from tai42_contract.app import TaiApp
from tai42_contract.presets import PresetInputSchemaSupport
from tai42_contract.secrets import SecretValue
from tai42_kit.compute import ComputeWorkerLostError
from tai42_kit.presets.testing import StoredPresets
from tai42_kit.utils.data import JqBudgetExceededError

from tai42_skeleton.presets import bind as bind_module
from tai42_skeleton.presets.bind import merge_fixed, preset_bind
from tai42_skeleton.presets.maps import PresetMapError
from tai42_skeleton.tools.binding.in_process_run import in_process_answer, in_process_body
from tai42_skeleton.tools.binding.secret_tool import _SecretRevealingTool
from tai42_skeleton.tools.run_value import _tool_result_value, serialize_tool_result
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.edge_run import edge_run
from .._fakes.jq_owner_views import serve_broken_library, serve_owner_views
from ._bind_app_fakes import OneToolTools

pytestmark = pytest.mark.usefixtures("stored_presets")


class _FakePresets:
    def __init__(self, support: dict[str, PresetInputSchemaSupport]) -> None:
        self._support = support

    def input_schema_support(self, base_tool: str) -> PresetInputSchemaSupport | None:
        return self._support.get(base_tool)


class _FakeApp:
    def __init__(self, tool: Tool, support: dict[str, PresetInputSchemaSupport]) -> None:
        self.tools = OneToolTools(tool)
        self.presets = _FakePresets(support)


def _app(tool: Tool, support: dict[str, PresetInputSchemaSupport] | None = None) -> TaiApp:
    return cast("TaiApp", _FakeApp(tool, support or {}))


def _runner() -> Tool:
    def runner(payload: dict, image: str = "x") -> dict:
        """Echo what it was handed."""
        return {"payload": payload, "image": image}

    return Tool.from_function(runner, name="runner")


def _report() -> Tool:
    def report(city: str, units: str = "metric") -> dict:
        """Report the weather as an object."""
        return {"city": city, "units": units, "temp": 20}

    return Tool.from_function(report, name="report")


def _captioned_picture() -> Tool:
    def picture() -> list:
        """Return a caption and its picture."""
        return ["a caption", Image(data=b"image-bytes", format="png")]

    return Tool.from_function(picture, name="picture")


def _vault() -> Tool:
    def vault(account: str) -> dict:
        """Return a secret-bearing value."""
        return {"account": account, "token": SecretValue("tok-x")}

    return _SecretRevealingTool.from_function(vault, name="vault")


def _failing_connector() -> Tool:
    def connector(query: str) -> mcp.types.CallToolResult:
        """A mounted connector whose upstream call failed."""
        return mcp.types.CallToolResult(
            content=[mcp.types.TextContent(type="text", text="hub-err:upstream down")], isError=True
        )

    return _SecretRevealingTool.from_function(connector, name="connector")


async def _in_process(tool: Tool, arguments: dict[str, Any]) -> Any:
    """Run ``tool`` the way the in-process dispatch does: its body, then the answer made of its return."""
    returned = await in_process_body(tool.name, tool, FastMCP("in-process"))(arguments)
    return await in_process_answer(tool.name, tool, returned)


async def _mcp_edge(tool: Tool, arguments: dict[str, Any]) -> mcp.types.CallToolResult:
    """Run ``tool`` the way the MCP edge does: the result turned into the wire ``CallToolResult``."""
    reply = (await edge_run(tool, arguments)).to_mcp_result()
    if isinstance(reply, mcp.types.CallToolResult):
        return reply
    if isinstance(reply, tuple):
        content, structured = reply
        return mcp.types.CallToolResult(content=content, structuredContent=structured)
    return mcp.types.CallToolResult(content=reply)


_PLACE_SCHEMA = {
    "type": "object",
    "properties": {"place": {"type": "string"}},
    "required": ["place"],
    "additionalProperties": False,
}


# -- input map -----------------------------------------------------------------------------------


async def test_input_map_reshapes_the_caller_object_and_reads_fixed():
    tool = await preset_bind(
        _app(_runner()),
        "runner",
        {"image": "pinned"},
        name="p",
        input_schema=_PLACE_SCHEMA,
        input_map="{payload: {where: .place, img: $fixed.image}}",
    )
    assert tool.parameters == _PLACE_SCHEMA
    out = await edge_run(tool, {"place": "xy"})
    assert out.structured_content == {"payload": {"where": "xy", "img": "pinned"}, "image": "pinned"}


@pytest.mark.parametrize("run", [_in_process, _mcp_edge])
async def test_a_property_of_a_boolean_schema_may_be_left_out(run: Callable[[Tool, dict[str, Any]], Awaitable[Any]]):
    tool = await preset_bind(
        _app(_runner()),
        "runner",
        {},
        name="p",
        input_schema={"type": "object", "properties": {"any": True, "none": False}},
        input_map="{payload: .}",
    )
    for given in ({}, {"any": 1}):
        answered = await run(tool, given)
        value = answered.structuredContent if isinstance(answered, mcp.types.CallToolResult) else answered
        assert value == {"payload": given, "image": "x"}
    with pytest.raises(ToolArgumentsRefusedError, match="does not match the preset's input_schema"):
        await run(tool, {"none": 1})
    assert tool.parameters["properties"] == {"any": {}, "none": {"not": {}}}


async def test_input_map_reads_fixed_in_its_stored_form(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("P_IMAGE", "resolved-image")
    tool = await preset_bind(
        _app(_runner()),
        "runner",
        {"image": "!ENV ${P_IMAGE}"},
        name="p",
        input_schema=_PLACE_SCHEMA,
        input_map="{payload: {img: $fixed.image}}",
    )
    out = await edge_run(tool, {"place": "xy"})
    assert out.structured_content == {"payload": {"img": "!ENV ${P_IMAGE}"}, "image": "resolved-image"}


async def test_input_map_reads_the_converted_files_and_null_for_one_with_no_outcome():
    schema = {"type": "object", "properties": {"documents": {"type": "array", "items": {"type": "string"}}}}
    input_map = "{payload: {read: [.documents[] | $converted[.] | [.text, .url, .error]]}}"
    tool = await preset_bind(_app(_runner()), "runner", {}, name="p", input_schema=schema, input_map=input_map)
    converted = {
        "a": {"format": "text/plain", "tool": "reader", "url": "/a", "text": "Total 12", "error": None},
        "b": {"format": "text/plain", "tool": "reader", "url": None, "text": None, "error": "the file is locked"},
    }
    made = await tool.base_arguments({"documents": ["a", "b", "c"]}, converted)
    assert made == {
        "payload": {"read": [["Total 12", "/a", None], [None, None, "the file is locked"], [None, None, None]]}
    }


async def test_input_map_composes_in_the_view_of_the_owner_it_is_given(stored_presets: StoredPresets):
    serve_owner_views(deployment="def whose: 0;", alice='def whose: "alice";')
    tool = await preset_bind(
        _app(_runner()), "runner", {}, name="p", input_schema=_PLACE_SCHEMA, input_map="{payload: {whose: whose}}"
    )
    stored_presets.remove("p")
    assert await tool.base_arguments({"place": "xy"}, {}, "alice") == {"payload": {"whose": "alice"}}


async def test_input_map_validates_the_caller_object_first():
    tool = await preset_bind(
        _app(_runner()), "runner", {}, name="p", input_schema=_PLACE_SCHEMA, input_map="{payload: .}"
    )
    with pytest.raises(FastMCPValidationError, match="caller input does not match the preset's input_schema"):
        await edge_run(tool, {"place": 3})


async def test_a_caller_object_s_refusal_names_the_place_and_the_rule_and_not_the_value():
    tool = await preset_bind(
        _app(_runner()), "runner", {}, name="p", input_schema=_PLACE_SCHEMA, input_map="{payload: .}"
    )
    with pytest.raises(FastMCPValidationError) as refused:
        await edge_run(tool, {"place": ["a-value-of-the-caller"]})
    text = str(refused.value)
    assert "does not match schema at $.place: breaks the schema's 'type' rule" in text
    assert "a-value-of-the-caller" not in text


async def test_input_map_must_produce_an_object():
    tool = await preset_bind(_app(_runner()), "runner", {}, name="p", input_schema=_PLACE_SCHEMA, input_map=".place")
    with pytest.raises(ToolError) as caught:
        await edge_run(tool, {"place": "xy"})
    assert str(caught.value) == "preset 'p' input map must produce an object of the base tool's arguments, got str"


async def test_input_map_cannot_set_a_fixed_key():
    tool = await preset_bind(
        _app(_runner()),
        "runner",
        {"image": "pinned"},
        name="p",
        input_schema=_PLACE_SCHEMA,
        input_map='{payload: {}, image: "other"}',
    )
    with pytest.raises(ToolError) as caught:
        await edge_run(tool, {"place": "xy"})
    assert str(caught.value) == (
        "preset 'p' input map sets image, which the preset fixes; a fixed value cannot be overridden"
    )


async def test_input_map_deep_merges_nested_fixed_objects_and_refuses_a_nested_collision():
    fixed = {"payload": {"opts": {"a": 1}}}
    merged = await preset_bind(
        _app(_runner()),
        "runner",
        fixed,
        name="p",
        input_schema=_PLACE_SCHEMA,
        input_map="{payload: {opts: {b: .place}, where: .place}}",
    )
    out = await edge_run(merged, {"place": "xy"})
    assert out.structured_content == {"payload": {"opts": {"a": 1, "b": "xy"}, "where": "xy"}, "image": "x"}

    clash = await preset_bind(
        _app(_runner()),
        "runner",
        fixed,
        name="p",
        input_schema=_PLACE_SCHEMA,
        input_map="{payload: {opts: {a: .place}}}",
    )
    with pytest.raises(ToolError) as caught:
        await edge_run(clash, {"place": "xy"})
    assert str(caught.value) == (
        "preset 'p' input map sets payload.opts.a, which the preset fixes; a fixed value cannot be overridden"
    )


def test_merge_fixed_leaves_both_inputs_unchanged():
    mapped = {"payload": {"b": 2}}
    fixed = {"payload": {"a": 1}, "image": "i"}
    assert merge_fixed(mapped, fixed, preset="p") == {"payload": {"a": 1, "b": 2}, "image": "i"}
    assert mapped == {"payload": {"b": 2}}
    assert fixed == {"payload": {"a": 1}, "image": "i"}


@pytest.mark.parametrize("expression", ['error("boom " + $fixed.image)', "empty"])
async def test_input_map_failure_names_the_preset_and_quotes_nothing(expression: str):
    tool = await preset_bind(
        _app(_runner()),
        "runner",
        {"image": "pinned-secret-ish"},
        name="p",
        input_schema=_PLACE_SCHEMA,
        input_map=expression,
    )
    with pytest.raises(ToolError) as caught:
        await edge_run(tool, {"place": "xy"})
    assert str(caught.value) == "preset 'p' input map failed"
    assert "pinned" not in repr(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


async def test_an_input_map_composes_in_the_view_of_the_owner_the_preset_has_at_the_call(stored_presets: StoredPresets):
    asked = serve_owner_views(deployment="def whose: 0;", alice='def whose: "alice";', bob='def whose: "bob";')
    whose = "{payload: {whose: whose}}"
    tool = await preset_bind(_app(_runner()), "runner", {}, name="p", input_schema=_PLACE_SCHEMA, input_map=whose)
    assert asked == ["deployment"]
    for owner in ("alice", "bob"):
        stored_presets.put("p", owner=owner)
        out = await edge_run(tool, {"place": "xy"})
        assert out.structured_content == {"payload": {"whose": owner}, "image": "x"}
    stored_presets.put("p", owner="carol")
    with pytest.raises(ToolError, match=r"^preset 'p' input map failed$"):
        await edge_run(tool, {"place": "xy"})
    stored_presets.remove("p")
    with pytest.raises(ToolError, match=r"^preset p does not exist \(deleted\)$"):
        await edge_run(tool, {"place": "xy"})


async def test_a_library_that_does_not_build_refuses_a_map_and_no_preset_without_one():
    serve_broken_library()
    await preset_bind(_app(_runner()), "runner", {}, name="p")
    with pytest.raises(PresetMapError, match=r"^output_map is refused: jq library defs call each other in a cycle$"):
        await preset_bind(_app(_runner()), "runner", {}, name="p", output_map=".")


async def test_input_map_past_its_budget_is_a_tool_error(monkeypatch: pytest.MonkeyPatch):
    async def _slow(*args: Any, **kwargs: Any) -> Any:
        raise JqBudgetExceededError("jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed")

    monkeypatch.setattr(bind_module, "run_jq_first", _slow)
    tool = await preset_bind(
        _app(_runner()), "runner", {}, name="p", input_schema=_PLACE_SCHEMA, input_map="{payload: .}"
    )
    with pytest.raises(ToolError, match=r"^preset 'p' input map failed$"):
        await edge_run(tool, {"place": "xy"})


async def test_a_pool_fault_in_an_input_map_propagates(monkeypatch: pytest.MonkeyPatch):
    async def _worker_lost(*args: Any, **kwargs: Any) -> Any:
        raise ComputeWorkerLostError("the compute worker ended before it returned a result")

    monkeypatch.setattr(bind_module, "run_jq_first", _worker_lost)
    tool = await preset_bind(
        _app(_runner()), "runner", {}, name="p", input_schema=_PLACE_SCHEMA, input_map="{payload: .}"
    )
    with pytest.raises(ComputeWorkerLostError):
        await edge_run(tool, {"place": "xy"})


async def test_an_input_map_without_an_input_schema_is_refused_at_bind():
    with pytest.raises(PresetMapError, match="an input map needs an input schema"):
        await preset_bind(_app(_runner()), "runner", {}, name="p", input_map="{payload: .}")


async def test_an_input_map_needs_no_payload_support():
    # The fake app registers no input-schema support: the map decides where the caller's data goes.
    tool = await preset_bind(
        _app(_runner()), "runner", {}, name="p", input_schema=_PLACE_SCHEMA, input_map="{payload: ., image: .place}"
    )
    out = await edge_run(tool, {"place": "xy"})
    assert out.structured_content == {"payload": {"place": "xy"}, "image": "xy"}


# -- output stage ----------------------------------------------------------------------------------


async def test_output_map_object_on_both_doors_and_no_advertised_schema():
    tool = await preset_bind(_app(_report()), "report", {}, name="r", output_map="{place: .city, t: .temp}")
    assert tool.output_schema is None
    assert await _in_process(tool, {"city": "paris"}) == {"place": "paris", "t": 20}
    edge = await _mcp_edge(tool, {"city": "paris"})
    assert edge.isError is False
    assert edge.structuredContent == {"place": "paris", "t": 20}


async def test_a_mapped_scalar_is_content_alone_on_the_wire_as_the_preset_advertises_no_schema():
    tool = await preset_bind(_app(_report()), "report", {}, name="r", output_map=".temp")
    assert await _in_process(tool, {"city": "paris"}) == 20
    edge = await _mcp_edge(tool, {"city": "paris"})
    assert tool.output_schema is None
    assert edge.structuredContent is None
    assert [block.text for block in edge.content if isinstance(block, mcp.types.TextContent)] == ["20"]


async def test_an_output_map_reads_the_text_and_the_image_of_a_result_holding_both():
    tool = await preset_bind(
        _app(_captioned_picture()), "picture", {}, name="p", output_map="{caption: .[0], mime: .[1].mimeType}"
    )
    expected = {"caption": "a caption", "mime": "image/png"}
    assert await _in_process(tool, {}) == expected
    assert (await _mcp_edge(tool, {})).structuredContent == expected


async def test_output_schema_judges_the_mapped_value():
    schema = {"type": "object", "properties": {"t": {"type": "integer", "minimum": 100}}, "required": ["t"]}
    tool = await preset_bind(_app(_report()), "report", {}, name="r", output_map="{t: .temp}", output_schema=schema)
    assert tool.output_schema == schema
    with pytest.raises(ToolError) as caught:
        await _in_process(tool, {"city": "paris"})
    assert str(caught.value) == (
        "preset 'r' output does not match its output_schema: value does not match schema at $.t: "
        "20 is less than the minimum of 100"
    )
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    edge = await _mcp_edge_error(tool, {"city": "paris"})
    assert edge.startswith("preset 'r' output does not match its output_schema: ")


async def _mcp_edge_error(tool: Tool, arguments: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as caught:
        await edge_run(tool, arguments)
    return str(caught.value)


async def test_plain_output_schema_mismatch_is_the_preset_refusal():
    schema = {"type": "object", "properties": {"temp": {"type": "integer", "minimum": 100}}, "required": ["temp"]}
    tool = await preset_bind(_app(_report()), "report", {}, name="r", output_schema=schema)
    with pytest.raises(ToolError, match=r"^preset 'r' output does not match its output_schema: "):
        await edge_run(tool, {"city": "paris"})


async def test_output_map_past_its_budget_is_a_tool_error(monkeypatch: pytest.MonkeyPatch):
    from tai42_kit.presets import output_stage as kit_stage

    async def _slow(*args: Any, **kwargs: Any) -> Any:
        raise JqBudgetExceededError("jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed")

    monkeypatch.setattr(kit_stage, "run_jq_first", _slow)
    tool = await preset_bind(_app(_report()), "report", {}, name="r", output_map=".temp")
    with pytest.raises(ToolError, match=r"^preset 'r' output map failed$"):
        await edge_run(tool, {"city": "paris"})


async def test_a_pool_fault_in_an_output_map_propagates(monkeypatch: pytest.MonkeyPatch):
    from tai42_kit.presets import output_stage as kit_stage

    async def _worker_lost(*args: Any, **kwargs: Any) -> Any:
        raise ComputeWorkerLostError("the compute worker ended before it returned a result")

    monkeypatch.setattr(kit_stage, "run_jq_first", _worker_lost)
    tool = await preset_bind(_app(_report()), "report", {}, name="r", output_map=".temp")
    with pytest.raises(ComputeWorkerLostError):
        await edge_run(tool, {"city": "paris"})


async def test_output_map_over_a_secret_is_refused_on_both_doors():
    tool = await preset_bind(_app(_vault()), "vault", {}, name="v", output_map="{t: .token}")
    expected = "preset 'v' output map cannot run over a result that carries a secret"
    with pytest.raises(ToolError) as in_process:
        await _in_process(tool, {"account": "a"})
    assert str(in_process.value) == expected
    assert "tok-x" not in repr(in_process.value)
    with pytest.raises(ToolError) as edge:
        await edge_run(tool, {"account": "a"})
    assert str(edge.value) == expected
    assert "tok-x" not in repr(edge.value)


async def test_a_secret_result_that_breaks_its_schema_reads_value_free_text_on_both_doors():
    schema = {"type": "object", "properties": {"token": {"type": "string", "minLength": 6}}}
    tool = await preset_bind(_app(_vault()), "vault", {}, name="v", output_schema=schema)
    expected = (
        "preset 'v' output does not match its output_schema: value does not match schema at $.token: "
        "breaks the schema's 'minLength' rule: 6 (the value is not shown)"
    )
    for run in (_in_process(tool, {"account": "a"}), edge_run(tool, {"account": "a"})):
        with pytest.raises(ToolError) as caught:
            await run
        assert str(caught.value) == expected
        assert "tok-x" not in repr(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None


async def test_a_conforming_secret_result_stays_sealed_in_process():
    schema = {"type": "object", "properties": {"token": {"type": "string", "minLength": 3}}}
    tool = await preset_bind(_app(_vault()), "vault", {}, name="v", output_schema=schema)
    value = await _in_process(tool, {"account": "a"})
    assert isinstance(value["token"], SecretValue)


async def test_an_error_result_passes_the_output_stage_untouched():
    schema = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}
    for output_map, output_schema in (("{mapped: .}", None), (None, schema)):
        tool = await preset_bind(
            _app(_failing_connector()), "connector", {}, name="c", output_map=output_map, output_schema=output_schema
        )
        result = await edge_run(tool, {"query": "q"})
        assert result.is_error is True
        edge = cast("mcp.types.CallToolResult", result.to_mcp_result())
        assert edge.isError is True
        assert [block.text for block in edge.content if isinstance(block, mcp.types.TextContent)] == [
            "hub-err:upstream down"
        ]
        assert _tool_result_value(result) == serialize_tool_result(result.to_mcp_result())
