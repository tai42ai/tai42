"""Two neutral team kinds and one neutral personal kind over in-memory stores, registered as a plugin's kind registers.

:func:`installed_team_kinds` binds a fresh app holding the three registrations, principal rows
for an administrator, two makers and a service principal, and the person each belongs to.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.operations.limits.person import Person, PersonNotFoundError
from tai42_skeleton.ownership import team_things

ADMIN = "p-admin"
MAKER = "p-maker"
OTHER = "p-other"
SERVICE = "p-service"

GADGETS = OwnedKind(level=OwnershipLevel.TEAM, key="gadgets", noun=KindNoun(one="gadget", many="gadgets"))
WIDGETS = OwnedKind(level=OwnershipLevel.TEAM, key="widgets", noun=KindNoun(one="widget", many="widgets"))
KEEPSAKES = OwnedKind(level=OwnershipLevel.PERSONAL, key="keepsakes", noun=KindNoun(one="keepsake", many="keepsakes"))


class Gadget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = GADGETS


class Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = WIDGETS


class Keepsake(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = KEEPSAKES


class TeamKindStore:
    """One kind's records by name, every ``enabled`` write the registration made, and every record an act locked."""

    def __init__(self, records: dict[str, OwnedRecord]) -> None:
        self.records = records
        self.writes: list[tuple[str, bool]] = []
        self.locked: list[str] = []

    async def read_all(self) -> list[tuple[str, OwnedRecord]]:
        return list(self.records.items())

    async def rewrite(self, name: str, _as_read: OwnedRecord, new: OwnedRecord) -> None:
        if new.enabled != self.records[name].enabled:
            self.writes.append((name, new.enabled))
        self.records[name] = new


def _private(cls: type[OwnedRecord], owner: str, *, enabled: bool = True) -> OwnedRecord:
    return cls(owner=owner, enabled=enabled)


def _shared(cls: type[OwnedRecord], owner: str, *, enabled: bool = True) -> OwnedRecord:
    return cls(owner=owner, visibility="shared", shared_with="*", enabled=enabled)


def installed_team_kinds(monkeypatch: pytest.MonkeyPatch) -> dict[str, TeamKindStore]:
    """Bind the app holding the three kinds, access control on, and answer each kind's store by its key."""
    gadgets = TeamKindStore(
        {
            "g-own-disabled": _private(Gadget, ADMIN, enabled=False),
            "g-own-enabled": _private(Gadget, ADMIN),
            "g-maker-private": _private(Gadget, MAKER),
            "g-maker-shared": _shared(Gadget, MAKER),
            "g-maker-shared-disabled": _shared(Gadget, MAKER, enabled=False),
            "g-other-private": _private(Gadget, OTHER),
        }
    )
    widgets = TeamKindStore({"w-maker-private": _private(Widget, MAKER), "w-other-shared": _shared(Widget, OTHER)})
    keepsakes = TeamKindStore({"k-maker": _private(Keepsake, MAKER)})
    app = TaiMCP(name="team-things")
    for kind, store in ((GADGETS, gadgets), (WIDGETS, widgets), (KEEPSAKES, keepsakes)):
        app.ownership.register(whole_store_registration(kind, read_all=store.read_all, rewrite=store.rewrite))
    monkeypatch.setattr(instance, "_app", app)
    rows = {principal: {"kind": "human"} for principal in (ADMIN, MAKER, OTHER)} | {SERVICE: {"kind": "service"}}

    class _Principals:
        async def get_principal(self, principal: str) -> dict[str, Any] | None:
            return rows.get(principal)

        @asynccontextmanager
        async def shared_guard_txn(self, _user_ids: Collection[str]) -> AsyncIterator[SimpleNamespace]:
            yield SimpleNamespace(connection=None, principals={})

    stores = {"gadgets": gadgets, "widgets": widgets, "keepsakes": keepsakes}

    async def lock(_conn: object, kind: str, names: Collection[str]) -> None:
        if kind in stores:
            stores[kind].locked.extend(names)

    async def person_of(principal: str) -> Person:
        if principal not in rows:
            raise PersonNotFoundError(principal)
        key = principal if rows[principal]["kind"] == "human" else None
        return Person(key=key, principal_ids=(principal,))

    settings = AccessControlSettings(enable=True)
    monkeypatch.setattr(team_things, "access_control_settings", lambda: settings)
    monkeypatch.setattr(team_things, "access_control_store", _Principals)
    monkeypatch.setattr(team_things, "person_of_principal", person_of)
    monkeypatch.setattr(team_things, "lock_owned_records", lock)
    return stores
