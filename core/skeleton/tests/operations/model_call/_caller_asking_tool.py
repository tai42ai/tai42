"""A neutral tool whose body asks its caller, loaded by a manifest so an extension can branch it."""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.tools import TOOL_META_PAUSES

from ._asking_platform import ask_call


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
async def confirm(subject: str, ask: bool = True) -> Any:
    """Confirm ``subject`` with the caller, or at once where ``ask`` is false."""
    if not ask:
        return f"{subject} confirmed"
    return await tai42_app.tools.run_tool("ask", ask_call(subject, to="caller")["args"])
