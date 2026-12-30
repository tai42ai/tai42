"""The interactions family's caller door, held once for every module of the family that registers under it."""

from __future__ import annotations

from tai42_contract.doors import DoorDeclaration

#: The interactions family's door: the list, the stream and the in-app answer, cancel and react.
API_INTERACTIONS_DOOR = DoorDeclaration(
    name="api:interactions",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run",),
    studio_page=None,
    owner=__name__,
)
