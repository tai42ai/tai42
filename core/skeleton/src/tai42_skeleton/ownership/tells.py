"""The ownership acts' three notifications: to a former owner, to an end's administrators, to a re-enabled principal.

Each text is read off its act's row and never off a principal row; each is the platform's write —
no ``owner``, ``key`` or ``about`` — addressed to its one reader by the row's principal and kind,
its ``id`` named from the row's table, its ``id`` and the reader, so a second write of it is the
same notification to the read.
"""

from __future__ import annotations

from tai42_contract.access_control.models import PrincipalKind, reads_its_own_feed

from tai42_skeleton.access_control.write_audience import Addressee
from tai42_skeleton.channels.notifications_sink import notification_id, record_notification
from tai42_skeleton.ownership.end_rows import EndRow, KindNames, ThingHolders
from tai42_skeleton.ownership.transfer_rows import TransferRow

_NEEDS_KEY_TAIL = (
    "(a route targeting a session, a session of yours too; one naming a connection, a connection of yours or "
    "the deployment's shared one too)"
)


def transfer_text(row: TransferRow, noun: str) -> str:
    """The former owner's notification of ``row``, ``noun`` the kind's one-form noun."""
    whose = "your" if reads_its_own_feed(row.former_owner_kind) else f"{row.former_owner_name}'s"
    return (
        f"{row.transferred_by_name} transferred {whose} {noun} {row.name} to {row.owner_name} "
        f"at {row.transferred_at.isoformat()}."
    )


def _groups(groups: list[KindNames]) -> list[KindNames]:
    return [group for group in groups if group.names]


def _dependents(thing: ThingHolders) -> str:
    return f"{thing.noun} {thing.name} ({', '.join(holder.summary for holder in thing.holders)})"


def administrator_text(row: EndRow) -> str:
    """The administrator's notification of the end ``row``; a clause with nothing in it is left out."""
    clauses = [f"{row.principal_name}'s account was {row.kind}."]
    if row.expired:
        clauses.append(f"Expired: {len(row.expired)} sessions.")
    if row.revoked:
        names = ", ".join(item.name for item in row.revoked)
        clauses.append(f"Revoked: {len(row.revoked)} connections ({names}).")
    not_at_vendor = [item.name for item in row.revoked if item.vendor_revocation not in (None, "revoked")]
    if not_at_vendor:
        clauses.append(f"Not revoked at the vendor, revoke there: {', '.join(not_at_vendor)}.")
    removed = _groups(row.removed_with_account)
    if removed:
        listed = ", ".join(f"{len(group.names)} {group.noun} ({', '.join(group.names)})" for group in removed)
        clauses.append(f"Removed with the account: {listed}.")
    gone = {(group.kind, name) for group in removed for name in group.names}
    depended_on = [_dependents(thing) for thing in row.holders if (thing.kind, thing.name) in gone]
    if depended_on:
        clauses.append(f"Used by others, whose uses fail from now on: {'; '.join(depended_on)}.")
    passed = _groups(row.passed)
    if passed:
        counts = ", ".join(f"{len(group.names)} {group.noun}" for group in passed)
        names = ", ".join(name for group in passed for name in group.names)
        clauses.append(f"Passed to you: {counts} ({names}).")
    if row.needs_key:
        clauses.append(f"Need a key of yours to run as: {', '.join(row.needs_key)} {_NEEDS_KEY_TAIL}.")
    return " ".join(clauses)


def owner_text(row: EndRow) -> str:
    """The re-enabled principal's notification of its end ``row``: who disabled it and what passed to whom."""
    own_feed = reads_its_own_feed(row.principal_kind)
    account = "your account" if own_feed else f"{row.principal_name}'s account"
    opening = f"{row.performed_by_name} disabled {account} at {row.written_at.isoformat()}."
    passed = _groups(row.passed)
    if not passed:
        whose = "yours" if own_feed else f"{row.principal_name}'s"
        return f"{opening} Nothing of {whose} passed to {row.administrator_name}."
    listed = ", ".join(f"{len(group.names)} {group.noun} ({', '.join(group.names)})" for group in passed)
    return f"{opening} Passed to {row.administrator_name}: {listed}."


async def _tell(text: str, table: str, row_id: str, principal: str, kind: PrincipalKind) -> None:
    await record_notification(
        text,
        address=Addressee(principal=principal, kind=kind),
        notification_id=notification_id(table, row_id, principal),
    )


async def tell_former_owner(row: TransferRow, noun: str) -> None:
    """Write the former owner's notification of the transfer ``row``."""
    await _tell(transfer_text(row, noun), "owner_transfers", row.id, row.former_owner, row.former_owner_kind)


async def tell_administrator(row: EndRow, reader: str, kind: PrincipalKind) -> None:
    """Write the end ``row``'s notification to the administrator ``reader`` of ``kind``."""
    await _tell(administrator_text(row), "principal_ends", row.id, reader, kind)


async def tell_ended_principal(row: EndRow) -> None:
    """Write the end ``row``'s notification to its principal, enabled again."""
    await _tell(owner_text(row), "principal_ends", row.id, row.principal, row.principal_kind)


__all__ = [
    "administrator_text",
    "owner_text",
    "tell_administrator",
    "tell_ended_principal",
    "tell_former_owner",
    "transfer_text",
]
