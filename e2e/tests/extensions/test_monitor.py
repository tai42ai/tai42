"""The ``monitor`` builtin tool extension (WRAPPER) through the stack.

Observable effect: every outermost dispatch holds its ``run`` span current, so the branch
tool's call belongs to that trace and the extension suppresses itself. The fixture monitoring
backend records every span it opens onto the probe channel (``e2e:rec:monitor_spans``), so
calling ``e2e_echo_monitor`` leaves one span record carrying its call input: the ``run`` span,
none of the extension's."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_contract.monitoring import RUN_ATTRIBUTION_TRACE_NAME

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


async def test_monitor_suppresses_itself_under_the_run_span_of_the_call(
    extensions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    payload = f"monitored-{uniq('body')}"

    async with extensions_stack.mcp() as mcp:
        result = await mcp.call_tool("e2e_echo_monitor", {"payload": payload})
    assert payload in str(result.data)

    matching = await _emitted_spans(extensions_stack, payload, message="the call never recorded a span")
    assert len(matching) == 1, f"the call recorded other than one span: {matching}"
    span = matching[0]
    assert span["name"] == RUN_ATTRIBUTION_TRACE_NAME, f"the call's span was not its run span: {span}"
    assert span["kind"] == "CHAIN", f"the run span was not a CHAIN span: {span}"
