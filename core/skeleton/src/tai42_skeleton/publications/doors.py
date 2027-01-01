"""The doors of the published surface."""

from __future__ import annotations

from tai42_contract.doors import DoorDeclaration

#: The door a visitor's request for a publication enters through: a visitor is nobody, and it starts no run.
PUBLISHED_DOOR = DoorDeclaration(
    name="published",
    identity="public",
    thread="none",
    studio_page="publishing",
    owner=__name__,
)

#: The door a published page calls its publication's tools through, as what the publication's ownership names.
PUBLISHED_TOOLS_DOOR = DoorDeclaration(
    name="published-tools",
    identity="record",
    thread="one-shot",
    may_start=("tool-run", "model-call"),
    owner=__name__,
)
