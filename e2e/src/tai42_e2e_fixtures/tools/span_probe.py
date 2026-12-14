"""The span probe: a tool whose run opens one generation span of its own."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.monitoring import SpanKind

GENERATION_SPAN = "e2e_span_probe.generation"


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_span_probe() -> str:
    """Open and end one ``LLM`` span through the active monitoring writer; return the span's name."""
    tai42_app.monitoring.active.writer.open_span(name=GENERATION_SPAN, kind=SpanKind.LLM).end()
    return GENERATION_SPAN
