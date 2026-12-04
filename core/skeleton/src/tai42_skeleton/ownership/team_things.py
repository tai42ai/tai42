"""The administrator's reach over the team things: the existence view and what each of the three acts reaches.

The view lists, of every kind registered as a team thing, another principal's records that are
private or disabled, and the caller's own disabled ones; it names each record's ``name``, its
kind's key, its ``owner`` and ``enabled``, and nothing else of it. The enable reaches every record
the view lists; the transfer and the disable reach another principal's alone. An act on anything
else is one refusal, whatever the record is. Each act reads the record, decides and writes under
the record's lock (:func:`team_thing_act`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass

from tai42_contract.ownership import (
    ExistenceQuery,
    OwnedKindRegistration,
    OwnedRecord,
    OwnershipLevel,
    existence_listed,
)

from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app import instance
from tai42_skeleton.operations.limits.person import PersonNotFoundError, person_of_principal
from tai42_skeleton.ownership.record_lock import lock_owned_records
from tai42_skeleton.ownership.settings import ownership_view_settings
from tai42_skeleton.ownership.team_thing_refusals import (
    AlreadyOwnedError,
    NotAPersonError,
    PrincipalMissingError,
    TeamThingOutOfReachError,
    UnregisteredTeamKindError,
)


@dataclass(frozen=True, slots=True)
class TeamThingRow:
    """One row of the existence view: what an administrator sees of a record."""

    name: str
    kind: str
    owner: str
    enabled: bool


@dataclass(frozen=True, slots=True)
class TeamThingCursor:
    """Where a page of the existence view ended: its last row's kind key and name."""

    kind: str
    name: str


@dataclass(frozen=True, slots=True)
class TeamThingPage:
    """One page of the existence view, and where the next begins (``None`` past the last row)."""

    items: list[TeamThingRow]
    next: TeamThingCursor | None


@dataclass(frozen=True, slots=True)
class TeamThing:
    """A record an administrator's act reaches: its kind's registration, its name and the record."""

    registration: OwnedKindRegistration
    name: str
    record: OwnedRecord


def team_registration(key: str) -> OwnedKindRegistration:
    """The registration of the team-thing kind ``key``; a key no team kind holds is refused."""
    for registration in _team_registrations():
        if registration.kind.key == key:
            return registration
    raise UnregisteredTeamKindError(key)


def _team_registrations() -> list[OwnedKindRegistration]:
    """Every team-thing kind's registration, in key order."""
    return [
        registration
        for registration in instance.app.ownership.registrations()
        if registration.kind.level is OwnershipLevel.TEAM
    ]


async def require_principal(principal: str) -> None:
    """Refuse an id no principal bears; with access control off the deployment's own is the one there is."""
    if not access_control_settings().enable:
        if principal != DEPLOYMENT_PRINCIPAL:
            raise PrincipalMissingError(principal)
        return
    if await access_control_store().get_principal(principal) is None:
        raise PrincipalMissingError(principal)


async def list_team_things(
    caller: str,
    *,
    owners: Sequence[str] | None,
    kind: str | None,
    after: TeamThingCursor | None,
) -> TeamThingPage:
    """One page of the existence view for the administrator ``caller``, in kind-key then name order.

    ``owners`` narrows to those principals' records, ``kind`` to one kind's; ``after`` is the
    previous page's ``next``. Each kind the page reaches is listed once, cut by its registration
    at the rows the page still needs.
    """
    if kind is not None:
        team_registration(kind)
    if after is not None:
        team_registration(after.kind)
    for owner in owners or ():
        await require_principal(owner)
    size = ownership_view_settings().page_size
    items: list[TeamThingRow] = []
    for registration in _team_registrations():
        key = registration.kind.key
        if (kind is not None and key != kind) or (after is not None and key < after.kind):
            continue
        query = ExistenceQuery(
            caller=caller,
            owners=tuple(owners) if owners else None,
            after_name=after.name if after is not None and key == after.kind else None,
            limit=size - len(items),
        )
        rows = await registration.list_for_existence(query)
        items.extend(TeamThingRow(name=row.name, kind=key, owner=row.owner, enabled=row.enabled) for row in rows)
        if len(items) == size:
            last = items[-1]
            return TeamThingPage(items=items, next=TeamThingCursor(kind=last.kind, name=last.name))
    return TeamThingPage(items=items, next=None)


async def _team_thing(kind: str, name: str) -> TeamThing:
    """The record ``name`` of the team-thing kind ``kind``.

    A key no kind is registered under is refused as the view refuses it; a personal kind's
    record, and no record, are the acts' one refusal.
    """
    try:
        registration = instance.app.ownership.registration(kind)
    except KeyError:
        raise UnregisteredTeamKindError(kind) from None
    if registration.kind.level is OwnershipLevel.TEAM:
        for stored_name, record in await registration.records_named((name,)):
            if stored_name == name:
                return TeamThing(registration=registration, name=name, record=record)
    raise TeamThingOutOfReachError(registration.kind, name)


@asynccontextmanager
async def team_thing_act(kind: str, name: str) -> AsyncIterator[SharedPrincipalGuard]:
    """The share of the principal guard's lock an act on ``kind``'s record ``name`` runs under, the record locked.

    The act reads the record, decides and writes inside the block, so it decides on the record
    as the act or the pass before it left it, and an end waits for it.
    """
    async with access_control_store().shared_guard_txn(()) as share:
        await lock_owned_records(share.connection, kind, (name,))
        yield share


async def another_makers_team_thing(caller: str, kind: str, name: str) -> TeamThing:
    """The record the transfer and the disable reach: another principal's, private or disabled."""
    thing = await _team_thing(kind, name)
    if thing.record.owner == caller or not existence_listed(caller, thing.record):
        raise TeamThingOutOfReachError(thing.registration.kind, name)
    return thing


async def listed_team_thing(caller: str, kind: str, name: str) -> TeamThing:
    """The record the enable reaches: every record the view lists, the caller's own disabled ones among them."""
    thing = await _team_thing(kind, name)
    if not existence_listed(caller, thing.record):
        raise TeamThingOutOfReachError(thing.registration.kind, name)
    return thing


async def disable_team_thing(caller: str, kind: str, name: str) -> TeamThingRow:
    """Disable another principal's private or disabled record; one disabled already is answered unchanged."""
    async with team_thing_act(kind, name):
        thing = await another_makers_team_thing(caller, kind, name)
        if thing.record.enabled:
            await thing.registration.write_enabled(name, False)
    return TeamThingRow(name=name, kind=kind, owner=thing.record.owner, enabled=False)


async def enable_team_thing(caller: str, kind: str, name: str) -> TeamThingRow:
    """Enable a record the view lists; one enabled already is answered unchanged."""
    async with team_thing_act(kind, name):
        thing = await listed_team_thing(caller, kind, name)
        if not thing.record.enabled:
            await thing.registration.write_enabled(name, True)
    return TeamThingRow(name=name, kind=kind, owner=thing.record.owner, enabled=True)


async def transfer_receiver(thing: TeamThing, to: str) -> str:
    """``to`` once it may receive ``thing``: a person's principal that does not own it already.

    An id no principal bears, and one no person holds — a service principal, the deployment's own —
    are refused, and so is the record's owner; the receiver's standing is read at the write.
    """
    await require_principal(to)
    try:
        person = await person_of_principal(to)
    except PersonNotFoundError:
        raise PrincipalMissingError(to) from None
    if person.key is None:
        raise NotAPersonError(to)
    if thing.record.owner == to:
        raise AlreadyOwnedError(thing.registration.kind, thing.name, to)
    return to


__all__ = [
    "TeamThing",
    "TeamThingCursor",
    "TeamThingPage",
    "TeamThingRow",
    "another_makers_team_thing",
    "disable_team_thing",
    "enable_team_thing",
    "list_team_things",
    "listed_team_thing",
    "require_principal",
    "team_registration",
    "team_thing_act",
    "transfer_receiver",
]
