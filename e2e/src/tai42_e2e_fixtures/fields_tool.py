"""A probe tool with an optional argument, run on a backend worker through its ``sync_task`` branch.

The tool answers ``"<text>:<count>"``, so a caller that leaves ``count`` out reads which value the
worker ran with: the tool's own default when nothing shipped for ``count``.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app


@tai42_app.tools.tool(tags={"e2e"})
def e2e_fields(text: str, count: int = 3) -> str:
    """Answer ``"<text>:<count>"`` for the arguments the run received."""
    return f"{text}:{count}"
