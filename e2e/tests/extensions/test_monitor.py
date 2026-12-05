"""The ``monitor`` builtin tool extension (WRAPPER) through the stack.

Observable effect: a standalone call of the branch tool is traced as one live
``SpanKind.TOOL`` span. The fixture monitoring backend records every span it opens
onto the probe channel (``e2e:rec:monitor_spans``), so calling ``e2e_echo_monitor``
must leave a span record naming the wrapped tool and carrying its call input."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.stack import TaiStack

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("probe-tools", "store:redis", "setting:extension:monitor", "setting:monitor-backend"),
]


def _spans_carrying(stack: TaiStack, needle: str) -> list[dict]:
    """The recorded monitor spans whose input carries ``needle``."""
    spans = decoded_records(stack, "monitor_spans")
    return [s for s in spans if needle in s.get("input", "")]


async def _emitted_spans(stack: TaiStack, needle: str, *, message: str) -> list[dict]:
    """The recorded monitor spans whose input carries ``needle``, once at least one is."""

    async def emitted() -> bool:
        return len(_spans_carrying(stack, needle)) >= 1

    await wait_for_async(emitted, deadline=5.0, message=message)
    return _spans_carrying(stack, needle)


async def test_monitor_emits_a_tool_span_for_a_standalone_call(
    extensions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    payload = f"monitored-{uniq('body')}"

    async with extensions_stack.mcp() as mcp:
        result = await mcp.call_tool("e2e_echo_monitor", {"payload": payload})
    assert payload in str(result.data)

    matching = await _emitted_spans(
        extensions_stack, payload, message="monitor extension never emitted a span for the call"
    )
    assert len(matching) == 1, f"monitor emitted the wrong number of spans: {matching}"
    span = matching[0]
    assert span["name"] == "e2e_echo", f"monitor span did not name the wrapped tool: {span}"
    assert span["kind"] == "TOOL", f"monitor span was not a TOOL span: {span}"


@pytest.mark.needs("mutable")
async def test_monitor_span_input_holds_only_the_arguments_the_caller_supplied(
    extensions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    name = uniq("monitored_preset")
    created = await extensions_stack.api().request_raw(
        "POST",
        "/api/presets",
        json={
            "name": name,
            "base_tool": "e2e_echo",
            "description": "echo of text and an optional suffix",
            "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "suffix": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            "input_map": '{payload: (.text + ":" + (.suffix // "none"))}',
            "extensions": [["monitor"]],
        },
    )
    assert created.status_code == 200, created.text

    marker = uniq("monitored")
    async with extensions_stack.mcp() as mcp:
        result = await mcp.call_tool(f"{name}_monitor", {"text": marker})
    assert result.data == f"{marker}:none"

    matching = await _emitted_spans(
        extensions_stack, marker, message="monitor extension never emitted a span for the preset call"
    )
    assert len(matching) == 1, f"monitor emitted the wrong number of spans: {matching}"
    span = matching[0]
    assert span["name"] == name, f"monitor span did not name the preset: {span}"
    assert span["kind"] == "TOOL", f"monitor span was not a TOOL span: {span}"
    assert json.loads(span["input"]) == {"args": [], "kwargs": {"text": marker}}, span
