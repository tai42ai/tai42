"""Run attribution lands on the run's OWN recorded span, not merely on the wrap.

The shared run chokepoint (``ToolBinding.run_tool``) wraps a drive in ``attribute_run`` so
the run's spans open INSIDE the ambient ``RunAttribution`` scope. The fixture monitoring
backend records every opened span STAMPED with the active attribution, so a spec proves the
span fell inside the scope — not merely that the scope was entered. A one-shot design that
enters and exits the scope before the span opens would leave the span un-attributed and FAIL
these tests.

The span opener is ``e2e_span_probe``, whose run opens one generation span through the active
monitoring writer and reports a cost on it: the attribution probe deposits a ``RunAttribution``
and dispatches it, and the recorder shows whether the span and its cost were stamped.
Backend-invariant, so ``backendless``.

The probe records DB is append-only and never flushed between runs, so every leg reads only
the spans it appended (a length diff) and correlates by a unique attribution tag.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable

import pytest

from tai42_e2e.manifests import build_minimal_stack
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import StackConfig, StackResources
from tai42_e2e.variants import Variants

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "probe-tools",
        "process",
        "store:redis",
        "setting:tai42_e2e_fixtures.monitor_backend",
        "setting:E2E_MONITOR_ACTIVE_TRACE=1",
    ),
]

# The span ``e2e_span_probe`` opens.
_GENERATION_SPAN = "e2e_span_probe.generation"


def _recording_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The minimal stack over the fixture monitoring backend, which enters the attribution
    scope only while it reports an active trace."""
    config = build_minimal_stack(res, variants)
    config.manifest["monitoring_module"] = "tai42_e2e_fixtures.monitor_backend"
    config.env["E2E_MONITOR_ACTIVE_TRACE"] = "1"
    return config


async def _drive_attributed(stack: TaiStack, tags: list[str], metadata: dict, *, cost_usd: float = 0.0) -> list[dict]:
    """Deposit ``RunAttribution`` then drive one ``e2e_span_probe`` run that costs ``cost_usd``
    through the run chokepoint; return the span records this call appended."""
    before = len(stack.records("monitor_spans"))
    async with stack.mcp() as mcp:
        await mcp.call_tool(
            "e2e_sandbox_attribution_probe",
            {
                "tags": tags,
                "metadata": metadata,
                "inner_tool": "e2e_span_probe",
                "inner_arguments": {"cost_usd": cost_usd},
            },
        )
    return decoded_records(stack, "monitor_spans")[before:]


async def _drive_unattributed(stack: TaiStack) -> list[dict]:
    """Drive one ``e2e_span_probe`` run with NO ambient attribution; return the span
    records this call appended."""
    before = len(stack.records("monitor_spans"))
    async with stack.mcp() as mcp:
        await mcp.call_tool("e2e_span_probe", {})
    return decoded_records(stack, "monitor_spans")[before:]


async def test_attribution_stamps_the_runs_own_span(fresh_stack, uniq: Callable[[str], str]) -> None:
    stack: TaiStack = fresh_stack(_recording_stack)

    # A run under a deposited attribution: its OWN generation span is recorded STAMPED with the
    # attribution's tags/metadata — proving the span opened inside the scope.
    tag = uniq("attr")
    metadata = {"origin": uniq("origin")}
    spans = [s for s in await _drive_attributed(stack, [tag], metadata) if s["name"] == _GENERATION_SPAN]
    assert len(spans) == 1, spans
    attribution = spans[0]["attribution"]
    assert attribution is not None, spans[0]
    assert tag in attribution["tags"], attribution
    assert attribution["metadata"] == metadata, attribution

    # A run with NO ambient attribution: its generation span carries no attribution — no
    # spurious stamp.
    plain = [s for s in await _drive_unattributed(stack) if s["name"] == _GENERATION_SPAN]
    assert len(plain) == 1, plain
    assert plain[0]["attribution"] is None, plain[0]


async def test_cost_is_groupable_by_attribution(fresh_stack, uniq: Callable[[str], str]) -> None:
    stack: TaiStack = fresh_stack(_recording_stack)

    # Runs under two DISTINCT attribution tag-sets: each run's cost is recorded under the
    # attribution of the run that spent it, so the costs of one tag-set sum apart from the
    # other's, read at the recorder without any billing module.
    tag_a = uniq("group-a")
    tag_b = uniq("group-b")
    before = len(stack.records("span_cost"))
    for tag, cost_usd in ((tag_a, 0.5), (tag_b, 0.125), (tag_a, 0.25)):
        await _drive_attributed(stack, [tag], {}, cost_usd=cost_usd)
    costs = decoded_records(stack, "span_cost")[before:]

    assert [cost["name"] for cost in costs] == [_GENERATION_SPAN] * 3, costs
    cost_by_tags: dict[tuple[str, ...], float] = defaultdict(float)
    for cost in costs:
        assert cost["attribution"] is not None, cost
        cost_by_tags[tuple(cost["attribution"]["tags"])] += cost["usage"]["cost_usd"]
    assert cost_by_tags == {(tag_a,): 0.75, (tag_b,): 0.125}, costs
