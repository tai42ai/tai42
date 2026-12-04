"""An ended principal's act after its record: the steps over what it works on, then its notifications.

The steps run in order — the sessions expired, the private connections revoked, a removal's personal
records removed, the shared connections and team things passed — each over the record's ``works_on``
and nothing else, each idempotent, each run whole under one share of the principal guard's lock,
taken before its first outside effect and held through its one write on the record, fenced by the
worker's hold and landing on a record not done alone. A step that finds the record done writes
nothing and stops: the enable ended the act. The pass's write sets ``done_at``; then the record's
readers are told — its administrator, or the remaining administrators where the principal ended
itself — where the reader stands enabled, and a ``disabled`` principal enabled again is told of
its end, under one share of the guard's lock from the record's read through its told writes.
Whoever holds the record completes it from where it stopped.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.connectors import CONNECTION_KIND
from tai42_contract.ownership import OwnerRewrite

from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.app import instance
from tai42_skeleton.connectors.service.connection_service.revocation import (
    remove_revoked_connection,
    revoke_connection,
)
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError
from tai42_skeleton.ownership.end_rows import (
    EndRow,
    KindNames,
    RevokedConnection,
    mark_administrator_told_on,
    mark_owner_told_on,
    read_end_on,
    release_end_on,
    write_step_on,
)
from tai42_skeleton.ownership.record_lock import lock_owned_records
from tai42_skeleton.ownership.tells import tell_administrator, tell_ended_principal
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.expire_now import expire_session_now

Step = Callable[[EndRow, SharedPrincipalGuard], Awaitable[EndRow]]


def _tallied(groups: list[KindNames], kind: str, noun: str, names: list[str]) -> list[KindNames]:
    """``groups`` with ``names`` under ``kind``, each name once, in the order first written."""
    others = [group for group in groups if group.kind != kind]
    earlier = next((group.names for group in groups if group.kind == kind), [])
    merged = [*earlier, *(name for name in names if name not in earlier)]
    return [*others, KindNames(kind=kind, noun=noun, names=merged)] if merged else others


async def _expire_sessions(row: EndRow, _share: SharedPrincipalGuard) -> EndRow:
    """Expire each listed session not ended for ``account_ended``, through the sessions' own operation."""
    expired = list(row.expired)
    for session_id in row.works_on.expire:
        if session_id not in expired and await expire_session_now(session_id, "account_ended"):
            expired.append(session_id)
    return dataclasses.replace(row, expired=expired)


async def _revoke_connections(row: EndRow, _share: SharedPrincipalGuard) -> EndRow:
    """Revoke each listed private connection at the vendor first, keeping the vendor's answer on the record."""
    revoked = list(row.revoked)
    done = {item.name for item in revoked}
    for connection_id in row.works_on.revoke:
        if connection_id in done:
            continue
        try:
            vendor_revocation = await revoke_connection(connection_id)
        except ConnectionNotFoundError:
            # Gone since the listing: nothing of it is left to revoke.
            continue
        revoked.append(RevokedConnection(name=connection_id, vendor_revocation=vendor_revocation))
    return dataclasses.replace(row, revoked=revoked)


async def _remove_with_account(row: EndRow, _share: SharedPrincipalGuard) -> EndRow:
    """A removal's private connections and personal records of a removable kind, removed with the account."""
    removed = list(row.removed_with_account)
    for group in row.works_on.remove:
        if group.kind == CONNECTION_KIND.key:
            for connection_id in group.names:
                await remove_revoked_connection(connection_id)
            removed = _tallied(removed, group.kind, group.noun, group.names)
            continue
        registration = instance.app.ownership.registration(group.kind)
        if registration.remove_with_owner is None:
            raise ValueError(f"owned kind {group.kind} is removed with no account")
        names = list(await registration.remove_with_owner(row.principal))
        removed = _tallied(removed, group.kind, group.noun, names)
    return dataclasses.replace(row, removed_with_account=removed)


async def _pass_things(row: EndRow, share: SharedPrincipalGuard) -> EndRow:
    """Pass each listed shared connection and team thing to the record's administrator as it stands.

    Each kind's listed records are locked before they are read, so a record an administrator's act
    moved meanwhile is read as that act left it.
    """
    passed = list(row.passed)
    needs_key = list(row.needs_key)
    if row.administrator == row.principal:
        return row
    for group in row.works_on.passes:
        registration = instance.app.ownership.registration(group.kind)
        moved: list[str] = []
        await lock_owned_records(share.connection, group.kind, group.names)
        for name, record in await registration.records_named(group.names):
            if record.owner == row.principal:
                await registration.rewrite_owner(
                    OwnerRewrite(
                        name=name,
                        owner=row.administrator,
                        transferred_by=row.performed_by,
                        transferred_at=datetime.now(UTC),
                    )
                )
            elif record.owner != row.administrator:
                continue
            moved.append(name)
            if record.runs_as is not None and name not in needs_key:
                needs_key.append(name)
        passed = _tallied(passed, group.kind, group.noun, moved)
    return dataclasses.replace(row, passed=passed, needs_key=needs_key)


async def _run_step(end_id: str, holder: str, step: Step, *, done: bool) -> EndRow | None:
    """Run ``step`` on the record as it stands, under one share of the guard's lock, and write what it did.

    ``None`` where the record is done or the hold is another's: nothing more is written.
    """
    async with access_control_store().shared_guard_txn(()) as share:
        row = await read_end_on(share.connection, end_id)
        if row.done_at is not None:
            return None
        stepped = await step(row, share)
        if not await write_step_on(share.connection, stepped, holder, done=done):
            return None
    return stepped


async def _run_steps(end_id: str, holder: str, kind: str) -> EndRow | None:
    """Run every step in order; ``None`` where one found the record done or its hold lost."""
    steps: list[Step] = [_expire_sessions, _revoke_connections]
    if kind == "removed":
        steps.append(_remove_with_account)
    row: EndRow | None = None
    for step in steps:
        row = await _run_step(end_id, holder, step, done=False)
        if row is None:
            return None
        if step is _expire_sessions:
            for session_id in row.expired:
                await hold_and_serve(session_id)
    return await _run_step(end_id, holder, _pass_things, done=True)


def _stands_enabled(principals: dict[str, dict[str, Any]], principal: str) -> bool:
    row = principals.get(principal)
    return row is not None and not row["disabled"]


async def _tell(end_id: str, holder: str) -> None:
    """Write the record's owed notifications, each with its told write; release the hold where a reader cannot read.

    One share of the guard's lock is held from the record's read through its told writes, so no
    end re-points the record or ends a reader between the reader's choice and its told write.
    """
    async with access_control_store().shared_guard_txn(()) as share:
        conn = share.connection
        row = await read_end_on(conn, end_id)
        standing = await share.read_principals({row.principal, row.administrator})
        owner_owed = row.kind == "disabled" and row.owner_told_at is None and _stands_enabled(standing, row.principal)
        if row.administrator_told_at is None:
            readers: list[tuple[str, PrincipalKind]] = []
            if row.self_ended:
                readers = [(admin, kind) for admin, kind in await share.enabled_admins() if admin != row.principal]
            elif _stands_enabled(standing, row.administrator):
                readers = [(row.administrator, row.administrator_kind)]
            if readers:
                for reader, kind in readers:
                    await tell_administrator(row, reader, kind)
                if not await mark_administrator_told_on(conn, row, holder, release=not owner_owed):
                    return
        if owner_owed:
            await tell_ended_principal(row)
            await mark_owner_told_on(conn, row.id, holder)
            return
        await release_end_on(conn, row.id, holder)


async def complete_end(row: EndRow, holder: str) -> None:
    """Complete the end ``row`` held by ``holder``: its steps where it is not done, then its notifications.

    A step that fails raises, the record not done and its hold lapsing with the lease.
    """
    if row.done_at is None and await _run_steps(row.id, holder, row.kind) is None:
        return
    await _tell(row.id, holder)


__all__ = ["complete_end"]
