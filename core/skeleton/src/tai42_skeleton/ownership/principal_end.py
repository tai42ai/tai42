"""An ended principal's act in the principal guard's transaction: what it works on, its refusals, and its record.

What a principal holds is listed through the ownership registry under the guard's lock, before any
write: its sessions that have not ended, its connections not yet ``revoked``, its records of every
team-thing kind and, for a removal, its private connections and its records of every personal kind
removed with an account. Its sessions expire and its private connections are revoked; its shared
connections and team things pass to the administrator performing the end — nothing passes where the
principal disables itself. An end that holds something and has nobody to receive it is refused.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.accounts.errors import PrincipalEndRefusedError
from tai42_contract.connectors import CONNECTION_KIND
from tai42_contract.ownership import OwnedKindRegistration, OwnershipLevel
from tai42_contract.sessions import SESSION_KIND, SessionRecord

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.app import instance
from tai42_skeleton.connectors.service.connection_service import load_record
from tai42_skeleton.ownership.end_rows import (
    EndKind,
    EndParty,
    EndRow,
    KindNames,
    WorksOn,
    insert_end_on,
    pending_receipts_on,
    repoint_receipts_on,
)
from tai42_skeleton.ownership.end_steps import close_open_ends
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


@dataclass(frozen=True, slots=True)
class OpenedEnd:
    """An end on record, held by this worker: its steps are owed once the guard's transaction commits."""

    row: EndRow
    holder: str


def _party(row: dict[str, Any]) -> EndParty:
    return EndParty(principal=row["user_id"], name=row["display_name"], kind=cast("PrincipalKind", row["kind"]))


def _group(registration: OwnedKindRegistration, names: list[str]) -> list[KindNames]:
    return [KindNames(kind=registration.kind.key, noun=registration.kind.noun.many, names=names)] if names else []


async def _works_on(principal: str, kind: EndKind, *, passes: bool) -> WorksOn:
    """What ``principal``'s end works on, read through every registered kind's listing by owner, once per kind.

    A listed connection's sharing and state are read through the connection service's read of it.
    """
    works_on = WorksOn()
    now = datetime.now(UTC)
    for registration in instance.app.ownership.registrations():
        names = [row.name for row in await registration.list_by_owner(principal)]
        if not names:
            continue
        key = registration.kind.key
        if key == SESSION_KIND.key:
            records = cast("list[tuple[str, SessionRecord]]", await registration.records_named(names))
            works_on.expire.extend(name for name, record in records if not has_ended(record, now))
        elif key == CONNECTION_KIND.key:
            connections = [(name, await load_record(name, include_expired=True)) for name in names]
            private = [(name, record) for name, record in connections if record.visibility == "private"]
            works_on.revoke.extend(name for name, record in private if record.state != "revoked")
            if kind == "removed":
                works_on.remove.extend(_group(registration, [name for name, _ in private]))
            if passes:
                shared = [name for name, record in connections if record.visibility == "shared"]
                works_on.passes.extend(_group(registration, shared))
        elif registration.kind.level is OwnershipLevel.TEAM:
            if passes:
                works_on.passes.extend(_group(registration, names))
        elif kind == "removed" and registration.remove_with_owner is not None:
            works_on.remove.extend(_group(registration, names))
    return works_on


async def list_principal_end(guard: PrincipalGuard, principal: str, kind: EndKind) -> ListedEnd:
    """List what ``principal``'s end works on under ``guard``, and refuse an end nobody can receive.

    Call it after the guard's own refusal and before the account's change. Refused with
    :class:`~tai42_contract.accounts.errors.PrincipalEndRefusedError`, nothing written, where the
    end holds something — what it works on and, for a removal, what still passes to the principal
    or is owed to them to read — and no administrator is bound (a bound principal with no row
    receives nothing), or the principal removes itself. An unknown principal raises ``KeyError``.
    """
    ended = await guard.read(principal)
    if ended is None:
        raise KeyError(f"cannot end unknown principal: {principal!r}")
    performer_id = acting_principal()
    performer_row = await guard.read(performer_id) if performer_id is not None else None
    performer = _party(performer_row) if performer_row is not None else None
    self_disable = kind == "disabled" and performer_id == principal
    works_on = await _works_on(principal, kind, passes=not self_disable)
    held = works_on.count()
    if kind == "removed":
        held += await pending_receipts_on(guard.connection, principal)
    if held and performer is None:
        raise PrincipalEndRefusedError(
            f"principal {principal} holds {held} things and no administrator is bound to receive them"
        )
    if held and kind == "removed" and performer_id == principal:
        raise PrincipalEndRefusedError(
            f"principal {principal} holds {held} things and they would pass to nobody: another administrator removes it"
        )
    return ListedEnd(principal=_party(ended), performer=performer, kind=kind, works_on=works_on)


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
        holder=holder,
    )
    return OpenedEnd(row=row, holder=holder)


__all__ = ["ListedEnd", "OpenedEnd", "list_principal_end", "record_principal_end"]
