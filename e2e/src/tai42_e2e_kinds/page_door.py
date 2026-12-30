"""The door the fake items' public pages are opened through; each item with a page registers it at its load."""

from __future__ import annotations

from tai42_contract.doors import DoorDeclaration

PAGE_DOOR = DoorDeclaration(
    name="plugin:tai42/e2e-agent-kinds:public",
    identity="public",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="tai42/e2e-agent-kinds",
)
