"""The doors the sessions operation declares."""

from __future__ import annotations

from tai42_contract.doors import DoorDeclaration

#: The agents family's door: the agent templates and the installed agent kinds.
API_AGENTS_DOOR = DoorDeclaration(
    name="api:agents",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run",),
    studio_page="agents",
    owner=__name__,
)

__all__ = ["API_AGENTS_DOOR"]
