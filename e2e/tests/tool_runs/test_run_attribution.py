"""Run attribution lands on the run's OWN recorded span, not merely on the wrap.

The shared run chokepoint (``ToolBinding.run_tool``) wraps a drive in ``attribute_run`` so
the run's spans open INSIDE the ambient ``RunAttribution`` scope. The fixture monitoring
backend records every opened span STAMPED with the active attribution, so a spec proves the
span fell inside the scope — not merely that the scope was entered. A one-shot design that
enters and exits the scope before the span opens would leave the span un-attributed and FAIL
these tests.

The span opener is ``e2e_span_probe``, whose run opens one span of its own through the active
monitoring writer: ``e2e_run_under_attribution`` deposits a ``RunAttribution`` and dispatches it,
and the recorder shows whether that span was stamped. Over ``extensions_stack`` (the fixture
monitoring backend and the probe tools). Backend-invariant, so ``backendless``.

The probe records DB is append-only and never flushed between runs, so every leg reads only
the spans it appended (a length diff) and correlates by a unique attribution tag.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.probe_records import decoded_records
from tai42_e2e.stack import TaiStack

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("probe-tools", "store:redis", "setting:monitor-backend"),
]

# The span ``e2e_span_probe`` opens.
_OWN_SPAN = "e2e_span_probe.own"


async def _drive_attributed(stack: TaiStack, tags: list[str], metadata: dict) -> list[dict]:
    """Deposit ``RunAttribution`` then drive one ``e2e_span_probe`` run through the run
    chokepoint; return the span records this call appended."""
    before = len(stack.records("monitor_spans"))
    async with stack.mcp() as mcp:
        await mcp.call_tool(
            "e2e_run_under_attribution",
            {"tags": tags, "metadata": metadata, "inner_tool": "e2e_span_probe", "inner_arguments": {}},
        )
    return decoded_records(stack, "monitor_spans")[before:]


async def _drive_unattributed(stack: TaiStack) -> list[dict]:
    """Drive one ``e2e_span_probe`` run with NO ambient attribution; return the span
    records this call appended."""
    before = len(stack.records("monitor_spans"))
    async with stack.mcp() as mcp:
        await mcp.call_tool("e2e_span_probe", {})
    return decoded_records(stack, "monitor_spans")[before:]


async def test_attribution_stamps_the_runs_own_span(extensions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    # A run under a deposited attribution: its OWN span is recorded STAMPED with the
    # attribution's tags/metadata — proving the span opened inside the scope.
    tag = uniq("attr")
    metadata = {"origin": uniq("origin")}
    spans = [s for s in await _drive_attributed(extensions_stack, [tag], metadata) if s["name"] == _OWN_SPAN]
    assert len(spans) == 1, spans
    attribution = spans[0]["attribution"]
    assert attribution is not None, spans[0]
    assert tag in attribution["tags"], attribution
    assert attribution["metadata"] == metadata, attribution

    # A run with NO ambient attribution: its span carries no attribution — no spurious stamp.
    plain = [s for s in await _drive_unattributed(extensions_stack) if s["name"] == _OWN_SPAN]
    assert len(plain) == 1, plain
    assert plain[0]["attribution"] is None, plain[0]


async def test_cost_is_groupable_by_attribution(extensions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    # Two runs under two DISTINCT attribution tag-sets land two distinguishable
    # attribution-stamped spans — the "cost groupable by attribution" property, read at the
    # recorder without any billing module.
    tag_a = uniq("group-a")
    tag_b = uniq("group-b")
    spans_a = [s for s in await _drive_attributed(extensions_stack, [tag_a], {}) if s["name"] == _OWN_SPAN]
    spans_b = [s for s in await _drive_attributed(extensions_stack, [tag_b], {}) if s["name"] == _OWN_SPAN]

    assert len(spans_a) == 1, spans_a
    assert len(spans_b) == 1, spans_b
    assert spans_a[0]["attribution"] is not None, spans_a[0]
    assert spans_b[0]["attribution"] is not None, spans_b[0]
    assert spans_a[0]["attribution"]["tags"] == [tag_a], spans_a[0]
    assert spans_b[0]["attribution"]["tags"] == [tag_b], spans_b[0]
    assert spans_a[0]["attribution"]["tags"] != spans_b[0]["attribution"]["tags"]
