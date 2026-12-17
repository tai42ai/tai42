"""The stored-template slot probe: a tool whose input carries a ``system_prompt`` stored-template slot."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_system_prompt_probe(system_prompt: TemplatedText | None = None) -> dict | None:
    """Return the ``system_prompt`` the run received, as given."""
    return None if system_prompt is None else system_prompt.model_dump(exclude_none=True)
