"""An ended principal's act after its record: the steps over what it works on, then its notifications.

The steps run in order — the sessions expired, the private connections revoked, a removal's personal
records removed, the shared connections and team things passed — each over the record's ``works_on``
and nothing else, each run whole under one share of the principal guard's lock, taken before its
first outside effect and held through its one write on the record, fenced by the worker's hold and
landing on a record not done alone. Each step tallies the part of its claim it finds done, then does
the rest; the same finding ends an act not done under the guard's exclusive lock, where the enable
or a later end of the principal meets it. A step that finds the record done writes nothing and
stops. The pass's write sets ``done_at``; then the record's
readers are told — its administrator, or the remaining administrators where the principal ended
itself — where the reader stands enabled, and a ``disabled`` principal enabled again is told of
its end, under one share of the guard's lock from the record's read through its told writes.
Whoever holds the record renews its hold while it completes it from where it stopped. Once the
record is written, whatever fails in completing the end is raised to the caller as the named error
and is the ownership completer's — the record not done or not told, its hold lapsing with the lease.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any

from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.connectors import CONNECTION_KIND
from tai42_contract.errors import CompletionOwedError
from tai42_contract.ownership import OwnedRecord, OwnerRewrite

from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.app import instance
from tai42_skeleton.connectors.service.connection_service import load_record
from tai42_skeleton.connectors.service.connection_service.revocation import (
    remove_revoked_connection,
    revoke_connection,
)
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError
from tai42_skeleton.ownership.end_rows import (
    EndRow,
    KindNames,
    RevokedConnection,
    close_end_on,
    mark_administrator_told_on,
    mark_owner_told_on,
    open_ends_on,
    read_end_on,
    release_end_on,
    renew_end_hold,
    write_step_on,
)
from tai42_skeleton.ownership.holds import run_renewing
from tai42_skeleton.ownership.owed_completion import PrincipalEndNotCompleteError, PrincipalEndNotToldError
from tai42_skeleton.ownership.record_lock import lock_owned_records
from tai42_skeleton.ownership.tells import tell_administrator, tell_ended_principal
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.expire_now import expire_session_now, session_expired_for

Step = Callable[[EndRow, SharedPrincipalGuard], Awaitable[EndRow]]
Found = Callable[[EndRow], Awaitable[EndRow]]


def _tallied(groups: list[KindNames], kind: str, noun: str, names: list[str]) -> list[KindNames]:
    """``groups`` with ``names`` under ``kind``, each name once, in the order first written."""
    others = [group for group in groups if group.kind != kind]
    earlier = next((group.names for group in groups if group.kind == kind), [])
    merged = [*earlier, *(name for name in names if name not in earlier)]
    return [*others, KindNames(kind=kind, noun=noun, names=merged)] if merged else others


def _untallied(group: KindNames, tallies: list[KindNames]) -> list[str]:
    """The names of ``group`` not yet in ``tallies`` under its kind."""
    done = next((tally.names for tally in tallies if tally.kind == group.kind), [])
    return [name for name in group.names if name not in done]


async def _expired_found(row: EndRow) -> EndRow:
    """``row`` with each listed session that stands expired for ``account_ended`` tallied."""
    expired = list(row.expired)
    for session_id in row.works_on.expire:
        if session_id not in expired and await session_expired_for(session_id, "account_ended"):
            expired.append(session_id)
    return dataclasses.replace(row, expired=expired)


async def _expire_sessions(row: EndRow, _share: SharedPrincipalGuard) -> EndRow:
    """Expire each listed session not ended for ``account_ended``, through the sessions' own operation."""
    row = await _expired_found(row)
    expired = list(row.expired)
    for session_id in row.works_on.expire:
        if session_id not in expired and await expire_session_now(session_id, "account_ended"):
            expired.append(session_id)
    return dataclasses.replace(row, expired=expired)


async def _revocations_found(row: EndRow) -> EndRow:
    """``row`` with each listed connection that stands ``revoked`` tallied with the vendor's answer it keeps."""
    revoked = list(row.revoked)
    done = {item.name for item in revoked}
    for connection_id in row.works_on.revoke:
        if connection_id in done:
            continue
        try:
            record = await load_record(connection_id, include_expired=True)
        except ConnectionNotFoundError:
            continue
        if record.state == "revoked":
            revoked.append(RevokedConnection(name=connection_id, vendor_revocation=record.vendor_revocation))
    return dataclasses.replace(row, revoked=revoked)


async def _revoke_connections(row: EndRow, _share: SharedPrincipalGuard) -> EndRow:
    """Revoke each listed private connection at the vendor first, keeping the vendor's answer on the record."""
    row = await _revocations_found(row)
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


async def _connection_gone(connection_id: str) -> bool:
    try:
        await load_record(connection_id, include_expired=True)
    except ConnectionNotFoundError:
        return True
    return False


async def _removals_found(row: EndRow) -> EndRow:
    """``row`` with each listed connection or personal record that is gone tallied as removed with the account."""
    removed = list(row.removed_with_account)
    for group in row.works_on.remove:
        names = _untallied(group, removed)
        if group.kind == CONNECTION_KIND.key:
            gone = [name for name in names if await _connection_gone(name)]
        else:
            present = {name for name, _ in await instance.app.ownership.registration(group.kind).records_named(names)}
            gone = [name for name in names if name not in present]
        removed = _tallied(removed, group.kind, group.noun, gone)
    return dataclasses.replace(row, removed_with_account=removed)


async def _remove_with_account(row: EndRow, _share: SharedPrincipalGuard) -> EndRow:
    """A removal's private connections and personal records of a removable kind, removed with the account."""
    row = await _removals_found(row)
    removed = list(row.removed_with_account)
    for group in row.works_on.remove:
        names = _untallied(group, removed)
        if not names:
            continue
        if group.kind == CONNECTION_KIND.key:
            for connection_id in names:
                await remove_revoked_connection(connection_id)
            removed = _tallied(removed, group.kind, group.noun, names)
            continue
        registration = instance.app.ownership.registration(group.kind)
        if registration.remove_with_owner is None:
            raise ValueError(f"owned kind {group.kind} is removed with no account")
        removed = _tallied(removed, group.kind, group.noun, list(await registration.remove_with_owner(row.principal)))
    return dataclasses.replace(row, removed_with_account=removed)


def _with_passed(row: EndRow, group: KindNames, moved: list[tuple[str, OwnedRecord]]) -> EndRow:
    """``row`` with ``moved``, records of ``group``'s kind now the administrator's, tallied as passed."""
    needs_key = list(row.needs_key)
    for name, record in moved:
        if record.runs_as is not None and name not in needs_key:
            needs_key.append(name)
    passed = _tallied(row.passed, group.kind, group.noun, [name for name, _ in moved])
    return dataclasses.replace(row, passed=passed, needs_key=needs_key)


def _pass_found(row: EndRow, record: OwnedRecord) -> bool:
    """Whether the pass's part for ``record`` is done: it is the record's administrator's."""
    return record.owner == row.administrator


async def _passes_found(row: EndRow) -> EndRow:
    """``row`` with each listed record that is the administrator's tallied as passed."""
    if row.administrator == row.principal:
        return row
    for group in row.works_on.passes:
        records = await instance.app.ownership.registration(group.kind).records_named(_untallied(group, row.passed))
        row = _with_passed(row, group, [(name, record) for name, record in records if _pass_found(row, record)])
    return row


async def _pass_things(row: EndRow, share: SharedPrincipalGuard) -> EndRow:
    """Pass each listed shared connection and team thing to the record's administrator as it stands.

    Each kind's listed records are locked, then the record is read again, so the pass acts on the
    claim and the records as an administrator's act left them meanwhile.
    """
    if row.administrator == row.principal:
        return row
    for group in row.works_on.passes:
        await lock_owned_records(share.connection, group.kind, group.names)
    row = await read_end_on(share.connection, row.id)
    for group in row.works_on.passes:
        registration = instance.app.ownership.registration(group.kind)
        moved: list[tuple[str, OwnedRecord]] = []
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
            elif not _pass_found(row, record):
                continue
            moved.append((name, record))
        row = _with_passed(row, group, moved)
    return row


_FOUND: tuple[Found, ...] = (_expired_found, _revocations_found, _removals_found, _passes_found)


async def close_open_ends(conn: Any, principal: str) -> None:
    """End every act on ``principal`` not done, each with what its steps are found to have done, on ``conn``.

    Call it under the guard's exclusive lock: no step of any record is in flight, so what is found
    done of a record's claim is that record's work.
    """
    for row in await open_ends_on(conn, principal):
        for found in _FOUND:
            row = await found(row)
        await close_end_on(conn, row)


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


async def _tell_reader(row: EndRow, reader: str, tell: Awaitable[None]) -> None:
    try:
        await tell
    except Exception as exc:
        raise PrincipalEndNotToldError(row.principal, row.kind, reader, exc) from exc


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
                    await _tell_reader(row, f"administrator {reader}", tell_administrator(row, reader, kind))
                if not await mark_administrator_told_on(conn, row, holder, release=not owner_owed):
                    return
        if owner_owed:
            await _tell_reader(row, f"principal {row.principal}", tell_ended_principal(row))
            await mark_owner_told_on(conn, row.id, holder)
            return
        await release_end_on(conn, row.id, holder)


async def _complete(row: EndRow, holder: str) -> None:
    if row.done_at is None and await _run_steps(row.id, holder, row.kind) is None:
        return
    await _tell(row.id, holder)


async def complete_end(row: EndRow, holder: str) -> None:
    """Complete the end ``row`` held by ``holder``: its steps where it is not done, then its notifications.

    The hold is renewed while it runs. Whatever fails in it is raised to the caller and is the
    ownership completer's, the record not done or not told, its hold lapsing with the lease: a
    notification that cannot be written as
    :class:`~tai42_skeleton.ownership.owed_completion.PrincipalEndNotToldError` naming its reader, the
    record done; any other failure — a step, the hold's renewal, or the notification phase's own
    reads, told writes or release — as
    :class:`~tai42_skeleton.ownership.owed_completion.PrincipalEndNotCompleteError`.
    """
    try:
        await run_renewing(partial(renew_end_hold, row.id, holder), _complete(row, holder))
    except CompletionOwedError:
        raise
    except Exception as exc:
        raise PrincipalEndNotCompleteError(row.principal, row.kind, exc) from exc


__all__ = ["close_open_ends", "complete_end"]
