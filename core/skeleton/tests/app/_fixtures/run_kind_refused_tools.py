"""A test-only tool declaring a run kind no tool may declare."""

from tai42_contract.app import tai42_app
from tai42_contract.tools import TOOL_META_RUN_KIND


@tai42_app.tools.tool(meta={TOOL_META_RUN_KIND: "turn"})
async def wrong_kind_job(q: str) -> str:
    """Declares ``turn``, which no tool may declare."""
    return q
