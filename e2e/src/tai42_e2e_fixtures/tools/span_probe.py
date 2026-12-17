"""The span probe: a tool whose run opens one span of its own through the active monitoring writer."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.monitoring import SpanKind

from tai42_e2e_fixtures.span_probe_names import OWN_SPAN


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_span_probe() -> str:
    """Open and end one span of the probe's own through the active monitoring writer; return its name."""
    tai42_app.monitoring.active.writer.open_span(name=OWN_SPAN, kind=SpanKind.CHAIN).end()
    return OWN_SPAN
