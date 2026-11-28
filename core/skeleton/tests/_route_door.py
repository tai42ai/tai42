"""The door the suite's own routes register under: a record door takes authed and public routes alike."""

from __future__ import annotations

from tai42_contract.doors import DoorDeclaration

TEST_ROUTES_DOOR = DoorDeclaration(name="test-routes", identity="record", thread="none", owner=__name__)
