"""The span probe: a tool whose run opens one generation span of its own and reports a cost on it."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.monitoring import SpanKind, TokenUsage

GENERATION_SPAN = "e2e_span_probe.generation"


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_span_probe(cost_usd: float = 0.0) -> str:
    """Record one ``LLM`` span that cost ``cost_usd`` through the active monitoring writer; return the span's name."""
    span = tai42_app.monitoring.active.writer.open_span(name=GENERATION_SPAN, kind=SpanKind.LLM)
    span.update(usage=TokenUsage(cost_usd=cost_usd))
    span.end()
    return GENERATION_SPAN
