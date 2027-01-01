"""An ended principal's act in the principal guard's transaction: what it works on, its refusals, and its record.

What a principal holds is listed through the ownership registry under the guard's lock, before any
write: its sessions, its connections not yet ``revoked`` and its records of every other kind. Its
sessions that have not ended expire and its private connections are revoked, and a removal takes those
connections and its records of every personal kind, its sessions among them, with the account, ends
its command sandboxes with their disks, and releases every share that names it. Its shared connections
and team things are what a removal's choice decides: kept, they pass to the administrator performing
the end; deleted, each is removed, a shared connection revoked first. A disable passes them, and
nothing passes where the principal disables itself.
An end with something to settle and no administrator bound to perform it is refused, and so is a principal's
removal of itself while it holds something, and a removal with no choice where the choice decides something.
:func:`refuse_principal_removal` answers the same of a removal of several principals, before the first goes.

What depends on each thing a removal takes is gathered with the listing and written on its record.
:func:`read_principal_end` answers the same two before the removal is asked for.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from tai42_contract.access_control import acting_principal
from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.accounts import OwnedChoice
from tai42_contract.accounts.errors import PrincipalEndRefusedError
from tai42_contract.connectors import CONNECTION_KIND
from tai42_contract.ownership import OwnershipLevel
from tai42_contract.sessions import SESSION_KIND, SessionRecord
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.command_server.person_sessions import command_session_ids
from tai42_skeleton.connectors.store.persistence import load_connection
from tai42_skeleton.operations.holders import account_end_holders, served_names
from tai42_skeleton.operations.live_config import live_judged_config
from tai42_skeleton.ownership.end_rows import (
    EndKind,
    EndParty,
    EndRow,
    KindNames,
    RemovedNames,
    ThingHolders,
    WorksOn,
    insert_end_on,
    pending_receipts_on,
    repoint_receipts_on,
)
from tai42_skeleton.ownership.end_steps import close_open_ends, record_removal
from tai42_skeleton.ownership.holds import new_holder_token
from tai42_skeleton.sessions.ended import has_ended

if TYPE_CHECKING:
    from tai42_skeleton.access_control.principals_mixin import PrincipalGuard


@dataclass(frozen=True, slots=True)
class ListedEnd:
    """An end listed under the guard, before the account's change: who ends, who performs it, and what it works on."""

    principal: EndParty
    performer: EndParty | None
    kind: EndKind
    works_on: WorksOn
    holders: list[ThingHolders]


@dataclass(frozen=True, slots=True)
class OpenedEnd:
    """An end on record, held by this worker: its steps are owed once the guard's transaction commits."""

    row: EndRow
    holder: str


@dataclass(frozen=True, slots=True)
class PrincipalEndReading:
    """What a removal of a principal would do: the things its choice decides, and what depends on what it removes."""

    owns: list[KindNames]
    used_by_others: list[ThingHolders]


@dataclass(frozen=True, slots=True)
class _RemovalActs:
    """What a removal does with what the principal owns: what it revokes, what it removes, and what passes."""

    revoke: list[str]
    remove: list[KindNames]
    passes: list[KindNames]


@dataclass(slots=True)
class _Owned:
    """What a principal owns, as an end sorts it.

    ``expire`` its sessions not ended; ``revoke`` and ``private`` its private connections, those not yet
    ``revoked`` and all of them; ``personal`` its records of the other personal kinds, its sessions
    ended or not among them; ``shared`` its shared connections; ``team`` its team things; ``records``
    the ``(kind, name)`` of each.
    """

    expire: list[str] = field(default_factory=list)
    revoke: list[str] = field(default_factory=list)
    private: list[str] = field(default_factory=list)
    shared: list[str] = field(default_factory=list)
    personal: list[KindNames] = field(default_factory=list)
    team: list[KindNames] = field(default_factory=list)
    records: set[tuple[str, str]] = field(default_factory=set)

    def chosen(self) -> list[KindNames]:
        """What a removal's choice decides: the shared connections and the team things."""
        return [*_connections(self.shared), *self.team]

    def removal_under(self, choice: OwnedChoice | None) -> _RemovalActs:
        """What a removal under ``choice`` does: what is private and personal goes, the rest as the choice says."""
        if choice == "delete":
            return _RemovalActs(
                revoke=[*self.revoke, *self.shared],
                remove=[*_connections([*self.private, *self.shared]), *self.personal, *self.team],
                passes=[],
            )
        return _RemovalActs(
            revoke=self.revoke, remove=[*_connections(self.private), *self.personal], passes=self.chosen()
        )


def _party(row: dict[str, Any]) -> EndParty:
    return EndParty(principal=row["user_id"], name=row["display_name"], kind=cast("PrincipalKind", row["kind"]))


def _connections(names: list[str]) -> list[KindNames]:
    return [KindNames(kind=CONNECTION_KIND.key, noun=CONNECTION_KIND.noun.many, names=names)] if names else []


async def _owned_by(principal: str) -> _Owned:
    """What ``principal`` owns, read through every registered kind's listing by owner, once per kind.

    A listed connection's sharing and state are read from its stored record.
    """
    owned = _Owned()
    now = datetime.now(UTC)
    for registration in instance.app.ownership.registrations():
        names = [row.name for row in await registration.list_by_owner(principal)]
        if not names:
            continue
        key = registration.kind.key
        owned.records.update((key, name) for name in names)
        if key == SESSION_KIND.key:
            records = cast("list[tuple[str, SessionRecord]]", await registration.records_named(names))
            owned.expire.extend(name for name, record in records if not has_ended(record, now))
        if key == CONNECTION_KIND.key:
            for name in names:
                facts = (await load_connection(name, include_expired=True, durable=True)).facts
                if facts.visibility == "shared":
                    owned.shared.append(name)
                    continue
                owned.private.append(name)
                if facts.state != "revoked":
                    owned.revoke.append(name)
        else:
            group = KindNames(kind=key, noun=registration.kind.noun.many, names=names)
            (owned.team if registration.kind.level is OwnershipLevel.TEAM else owned.personal).append(group)
    return owned


async def _shares_naming(principal: str) -> list[KindNames]:
    """The records shared with ``principal`` by name, read through each kind's listing by sharee, once per kind."""
    groups: list[KindNames] = []
    for registration in instance.app.ownership.registrations():
        if registration.list_by_sharee is None:
            continue
        names = list(await registration.list_by_sharee(principal))
        if names:
            groups.append(KindNames(kind=registration.kind.key, noun=registration.kind.noun.many, names=names))
    return groups


async def _with_served_names(groups: list[KindNames]) -> list[RemovedNames]:
    """``groups``, what a removal takes with the account, each with the served names bound under its things now."""
    return [
        RemovedNames(
            kind=group.kind,
            noun=group.noun,
            names=group.names,
            served_names=await served_names(group.kind, group.names),
        )
        for group in groups
    ]


async def _holders_of(removed: Sequence[RemovedNames], owned: _Owned) -> list[ThingHolders]:
    """What of others' depends on each of ``removed``, as the caller may read it, in ``removed``'s order."""
    if not removed:
        return []
    found: dict[tuple[str, str], list[ReferenceHolder]] = await account_end_holders(
        removed, owned.records, live_judged_config
    )
    return [
        ThingHolders(
            kind=group.kind,
            noun=instance.app.ownership.registration(group.kind).kind.noun.one,
            name=name,
            holders=found[group.kind, name],
        )
        for group in removed
        for name in group.names
        if (group.kind, name) in found
    ]


async def _works_on(
    principal: str, owned: _Owned, kind: EndKind, choice: OwnedChoice | None, *, passes: bool
) -> WorksOn:
    """What the end of ``principal``, the owner of ``owned``, works on.

    A disable removes and releases nothing and ends no command sandbox; a removal removes what ``choice``
    says, ends the principal's command sandboxes and releases every share naming the principal. A
    removal that takes records of a kind that removes none raises ``ValueError``.
    """
    if kind == "disabled":
        return WorksOn(expire=owned.expire, revoke=owned.revoke, passes=owned.chosen() if passes else [])
    acts = owned.removal_under(choice)
    for group in acts.remove:
        if group.kind != CONNECTION_KIND.key:
            record_removal(group.kind)
    return WorksOn(
        expire=owned.expire,
        revoke=acts.revoke,
        remove=await _with_served_names(acts.remove),
        passes=acts.passes,
        release=await _shares_naming(principal),
        sandbox=await command_session_ids(principal),
    )


async def _judged_end(
    guard: PrincipalGuard, principal: str, kind: EndKind, choice: OwnedChoice | None, *, leaving: Collection[str]
) -> tuple[ListedEnd, _Owned]:
    """``principal``'s end as ``guard`` finds it, its holders not gathered, with what the principal owns.

    ``leaving`` is the principals one removal takes together, ``principal`` among them. Refused with
    :class:`~tai42_contract.accounts.errors.PrincipalEndRefusedError`, nothing written, where the
    end has something to settle — what it works on and, for a removal, what still passes to the
    principal or is owed to them to read — and no administrator is bound (a bound principal with no
    row performs nothing); where the performer of a removal is one of ``leaving`` and any of it but a
    share naming the principal is to settle; and where a removal names no ``choice`` and the principal
    owns a team thing or a shared connection. An unknown principal raises ``KeyError``.
    """
    ended = await guard.read(principal)
    if ended is None:
        raise KeyError(f"cannot end unknown principal: {principal!r}")
    performer_id = acting_principal()
    performer_row = await guard.read(performer_id) if performer_id is not None else None
    performer = _party(performer_row) if performer_row is not None else None
    self_disable = kind == "disabled" and performer_id == principal
    owned = await _owned_by(principal)
    works_on = await _works_on(principal, owned, kind, choice, passes=not self_disable)
    receipts = await pending_receipts_on(guard.connection, principal) if kind == "removed" else 0
    to_settle = works_on.count() + receipts
    if to_settle and performer is None:
        raise PrincipalEndRefusedError(
            f"the end of principal {principal} has {to_settle} things to settle and no administrator is bound to "
            "perform it"
        )
    held = replace(works_on, release=[]).count() + receipts
    if held and kind == "removed" and performer_id in leaving:
        raise PrincipalEndRefusedError(
            f"principal {principal} holds {held} things and they would pass to nobody: another administrator removes it"
        )
    if kind == "removed" and choice is None and owned.chosen():
        raise PrincipalEndRefusedError(f"{ended['display_name']} owns things: choose to keep or delete them")
    return ListedEnd(principal=_party(ended), performer=performer, kind=kind, works_on=works_on, holders=[]), owned


async def list_principal_end(
    guard: PrincipalGuard, principal: str, kind: EndKind, choice: OwnedChoice | None = None
) -> ListedEnd:
    """List what ``principal``'s end works on under ``guard``, and refuse an end nobody can receive.

    ``choice`` is a removal's: whether the shared connections and team things the principal owns
    pass to the performer or are removed. Call it after the guard's own refusal and before the
    account's change. Refused as :func:`_judged_end` refuses it.
    """
    listed, owned = await _judged_end(guard, principal, kind, choice, leaving=(principal,))
    return replace(listed, holders=await _holders_of(listed.works_on.remove, owned))


async def refuse_principal_removal(
    guard: PrincipalGuard, principal: str, choice: OwnedChoice | None, *, leaving: Collection[str]
) -> None:
    """Raise what refuses the removal of ``principal`` under ``choice`` with the rest of ``leaving``; write nothing.

    The refusals are :func:`list_principal_end`'s, a performer who leaves too receiving nothing.
    """
    await _judged_end(guard, principal, "removed", choice, leaving=leaving)


async def read_principal_end(principal: str) -> PrincipalEndReading:
    """What a removal of ``principal`` would do, as the caller may read it; nothing is written.

    ``owns`` is what the removal's choice decides, empty where it is asked none; ``used_by_others``
    what of others' depends on each thing the removal takes where the choice is to delete.
    """
    owned = await _owned_by(principal)
    removed = await _with_served_names(owned.removal_under("delete").remove)
    return PrincipalEndReading(owns=owned.chosen(), used_by_others=await _holders_of(removed, owned))


async def record_principal_end(guard: PrincipalGuard, listed: ListedEnd) -> OpenedEnd | None:
    """Re-point what passes to the ended principal, end its earlier acts not done, and write the end's record.

    Call it after the account's change. An earlier act not done ends with what its steps are found
    to have done; what they had not done is this end's listing's. ``None`` where the end works on
    nothing: the account ends and no record is written.
    """
    performer = listed.performer
    if performer is not None and performer.principal != listed.principal.principal:
        await repoint_receipts_on(guard.connection, listed.principal.principal, performer)
    await close_open_ends(guard.connection, listed.principal.principal)
    if performer is None or not listed.works_on.count():
        return None
    holder = new_holder_token()
    row = await insert_end_on(
        guard.connection,
        end_id=str(uuid.uuid4()),
        principal=listed.principal,
        performer=performer,
        kind=listed.kind,
        works_on=listed.works_on,
        holders=listed.holders,
        holder=holder,
    )
    return OpenedEnd(row=row, holder=holder)


__all__ = [
    "ListedEnd",
    "OpenedEnd",
    "PrincipalEndReading",
    "list_principal_end",
    "read_principal_end",
    "record_principal_end",
    "refuse_principal_removal",
]
