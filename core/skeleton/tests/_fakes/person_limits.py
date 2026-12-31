"""In-memory per-person overrides for the limits doors' and the removals' tests.

A hold locks its person, so a second hold of the person waits for the first to land, as the
row lock makes it wait; a block that raises lands nothing.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from tai42_skeleton.operations.limits import store as store_module
from tai42_skeleton.operations.limits.store import PersonLimitsOverride


class _MemoryHeld:
    def __init__(self, override: PersonLimitsOverride) -> None:
        self.override = override
        self.written: PersonLimitsOverride | None = None

    async def put(self, override: PersonLimitsOverride) -> None:
        self.written = override


class MemoryPersonLimits:
    """The per-person overrides, in memory; ``removed`` lists every person a removal named, in order."""

    def __init__(self) -> None:
        self.rows: dict[str, PersonLimitsOverride] = {}
        self.removed: list[str] = []
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def get(self, person: str) -> PersonLimitsOverride:
        return self.rows.get(person, PersonLimitsOverride())

    async def all_overrides(self) -> dict[str, PersonLimitsOverride]:
        return dict(sorted(self.rows.items()))

    @asynccontextmanager
    async def held(self, person: str) -> AsyncIterator[_MemoryHeld]:
        async with self._locks[person]:
            held = _MemoryHeld(await self.get(person))
            yield held
            if held.written is not None:
                if held.written == PersonLimitsOverride():
                    self.rows.pop(person, None)
                else:
                    self.rows[person] = held.written

    async def remove(self, person: str, *, conn: object | None = None) -> None:
        self.removed.append(person)
        self.rows.pop(person, None)


def install_person_limits(monkeypatch: pytest.MonkeyPatch, store: MemoryPersonLimits) -> MemoryPersonLimits:
    """Make ``store`` the per-person overrides' store, the skeleton database configured for it."""
    monkeypatch.setattr(store_module, "_STORE", store)
    monkeypatch.setattr(store_module, "component_store_configured", lambda _component: True)
    return store
