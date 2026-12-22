"""The plugin's one door declaration, imported by each of its route modules."""

from __future__ import annotations

from tai42_contract.doors import DoorDeclaration

PLUGIN_DOOR = DoorDeclaration(
    name="plugin:acme/door-multi-router",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="acme/door-multi-router",
)
