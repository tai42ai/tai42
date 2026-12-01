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

#: The sessions family's door: open, input, stop, close, fork, rewind, files, media, events.
API_SESSIONS_DOOR = DoorDeclaration(
    name="api:sessions",
    identity="caller",
    thread="session",
    may_start=(),
    studio_page="sessions",
    owner=__name__,
)

#: An engine-originated event inside a session, for which the kind opens a turn: the session's own identity.
ENGINE_DOOR = DoorDeclaration(
    name="engine",
    identity="record",
    thread="session",
    may_start=(),
    studio_page="sessions",
    owner=__name__,
)

__all__ = ["API_AGENTS_DOOR", "API_SESSIONS_DOOR", "ENGINE_DOOR"]
