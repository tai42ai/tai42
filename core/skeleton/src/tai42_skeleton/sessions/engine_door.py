"""The door of an engine-originated turn: an event inside a session, for which the kind opens a turn."""

from __future__ import annotations

from tai42_contract.doors import DoorDeclaration

#: An engine-originated event inside a session, for which the kind opens a turn: the session's own identity.
ENGINE_DOOR = DoorDeclaration(
    name="engine",
    identity="record",
    thread="session",
    may_start=(),
    studio_page="sessions",
    owner=__name__,
)

__all__ = ["ENGINE_DOOR"]
