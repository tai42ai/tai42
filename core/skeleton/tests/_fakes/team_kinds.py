"""Two neutral team kinds and one neutral personal kind over in-memory stores, registered as a plugin's kind registers.

:func:`installed_team_kinds` binds a fresh app holding the three registrations, principal rows
for an administrator, two makers and a service principal, and the person each belongs to.
"""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from tai42_contract.ownership import (
    ExistenceQuery,
    KindNoun,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnedRecordRow,
    OwnershipLevel,
)
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.operations.limits.person import Person, PersonNotFoundError
from tai42_skeleton.ownership import team_things

ADMIN = "p-admin"
MAKER = "p-maker"
OTHER = "p-other"
SERVICE = "p-service"

GADGETS = OwnedKind(
    level=OwnershipLevel.TEAM, key="gadgets", feature="gadgets", noun=KindNoun(one="gadget", many="gadgets")
)
WIDGETS = OwnedKind(
    level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
)
KEEPSAKES = OwnedKind(
    level=OwnershipLevel.PERSONAL, key="keepsakes", feature="keepsakes", noun=KindNoun(one="keepsake", many="keepsakes")
)


class Gadget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = GADGETS


class Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = WIDGETS


class Keepsake(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = KEEPSAKES


class TeamKindStore:
    """One kind's records by name, how often they were read whole, every ``enabled`` write the registration made, every
    record an act locked and every existence page the registration was asked."""

    def __init__(self, records: dict[str, OwnedRecord]) -> None:
        self.records = records
        self.reads = 0
        self.writes: list[tuple[str, bool]] = []
        self.locked: list[str] = []
        self.asked: list[ExistenceQuery] = []

    async def read_all(self) -> list[tuple[str, OwnedRecord]]:
        self.reads += 1
        return list(self.records.items())

    async def rewrite(self, name: str, _as_read: OwnedRecord, new: OwnedRecord) -> None:
        if new.enabled != self.records[name].enabled:
            self.writes.append((name, new.enabled))
        self.records[name] = new


def removal_from(records: dict[str, OwnedRecord]) -> Callable[[str, Sequence[str]], Awaitable[Sequence[str]]]:
    """The removal with its owner of a kind that keeps ``records``."""

    async def remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
        leaving = records_to_remove(owner, names, records.items())
        for name in leaving:
            records.pop(name, None)
        return list(leaving)

    return remove_with_owner


def _registration(kind: OwnedKind, store: TeamKindStore) -> OwnedKindRegistration:
    """``kind``'s whole-store registration over ``store``, each existence page it is asked recorded on ``store``."""
    registration = whole_store_registration(kind, read_all=store.read_all, rewrite=store.rewrite)
    list_for_existence = registration.list_for_existence

    async def recorded(query: ExistenceQuery) -> Sequence[OwnedRecordRow]:
        store.asked.append(query)
        return await list_for_existence(query)

    return dataclasses.replace(registration, list_for_existence=recorded)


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
        app.ownership.register(_registration(kind, store))
    monkeypatch.setattr(instance, "_app", app)
    rows = {principal: {"kind": "human"} for principal in (ADMIN, MAKER, OTHER)} | {SERVICE: {"kind": "service"}}

    class _Principals:
        async def get_principal(self, principal: str) -> dict[str, Any] | None:
            return rows.get(principal)

    stores = {"gadgets": gadgets, "widgets": widgets, "keepsakes": keepsakes}

    @asynccontextmanager
    async def lock(kind: str, names: Collection[str]) -> AsyncIterator[SimpleNamespace]:
        if kind in stores:
            stores[kind].locked.extend(names)
        yield SimpleNamespace(connection=None, principals={})

    async def person_of(principal: str) -> Person:
        if principal not in rows:
            raise PersonNotFoundError(principal)
        key = principal if rows[principal]["kind"] == "human" else None
        return Person(key=key, principal_ids=(principal,))

    settings = AccessControlSettings(enable=True)
    monkeypatch.setattr(team_things, "access_control_settings", lambda: settings)
    monkeypatch.setattr(team_things, "access_control_store", _Principals)
    monkeypatch.setattr(team_things, "person_of_principal", person_of)
    monkeypatch.setattr(team_things, "records_locked_under_share", lock)
    return stores
