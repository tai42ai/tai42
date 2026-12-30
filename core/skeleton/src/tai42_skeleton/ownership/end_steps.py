"""An ended principal's act after its record: the steps over what it works on, then its notifications.

The steps run in order — the sessions expired, the connections revoked, a removed principal's command
sandboxes ended with their disks, the shares naming it released, what a removal takes removed, one kind
a step, every kind handed what was, the shared connections and team things passed — each over the
record's ``works_on`` and nothing else, each run whole under one share of the principal guard's lock,
taken before its first outside effect and held through its one write on the record, fenced by the
worker's hold and landing on a record not done alone. Each step tallies the part of
its claim it finds done, then does the rest; the same finding ends an act not done under the guard's
exclusive lock, where the enable or a later end of the principal meets it. A step that finds the
record done writes nothing and stops. The pass's write sets ``done_at``; then the record's readers
are told — its administrator, or the remaining administrators where the principal ended itself —
where the reader stands enabled, and a ``disabled`` principal enabled again is told of its end,
under one share of the guard's lock from the record's read through its told writes. Whoever holds
the record renews its hold while it completes it from where it stopped. Once the record is written,
whatever fails in completing the end is raised to the caller as the named error and is the ownership
completer's — the record not done or not told, its hold lapsing with the lease.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final, cast

from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.backend.scheduling import SCHEDULE_KIND
from tai42_contract.connectors import CONNECTION_KIND, ConnectionFacts
from tai42_contract.conversations import ROUTE_KIND
from tai42_contract.errors import CompletionOwedError
from tai42_contract.hooks.models import HOOK_KIND
from tai42_contract.ownership import OwnedRecord, OwnerRewrite, RemovedRecords
from tai42_contract.sessions import SESSION_KIND
from tai42_kit.ownership import records_to_remove

from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.app import instance
from tai42_skeleton.connectors.command_server.person_sessions import end_command_sessions
from tai42_skeleton.connectors.service.connection_service.revocation import (
    remove_revoked_connection,
    revoke_connection,
)
from tai42_skeleton.hooks.trigger_links import TRIGGER_LINK_KIND
from tai42_skeleton.ownership.end_rows import (
    EndRow,
    KindNames,
    RemovedNames,
    RevokedConnection,
    WorksOn,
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
from tai42_skeleton.ownership.transfer_settle import settle_transfers_on
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.expire_now import expire_session_now, session_expired_for
from tai42_skeleton.storage.file_renders import renders_dropped_once

Step = Callable[[EndRow, SharedPrincipalGuard], Awaitable[EndRow]]
Found = Callable[[EndRow], Awaitable[EndRow]]

# The kinds whose record fires as the key it names, so that one naming none fires nothing.
_KEYED_KINDS: Final = frozenset(kind.key for kind in (HOOK_KIND, SCHEDULE_KIND, ROUTE_KIND, TRIGGER_LINK_KIND))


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
    expired = list(row.expired)
    for session_id in row.works_on.expire:
        if session_id not in expired and await expire_session_now(session_id, "account_ended"):
            expired.append(session_id)
    return dataclasses.replace(row, expired=expired)


async def _standing(kind: str, names: list[str]) -> dict[str, OwnedRecord]:
    """The record of each of ``kind``'s ``names`` that stands, whoever's it is."""
    if not names:
        return {}
    return dict(await instance.app.ownership.registration(kind).records_named(names))


def _unrevoked(row: EndRow) -> list[str]:
    done = {item.name for item in row.revoked}
    return [name for name in row.works_on.revoke if name not in done]


def _with_revoked(row: EndRow, connections: dict[str, ConnectionFacts]) -> EndRow:
    """``row`` with each of ``connections`` that stands ``revoked`` as the principal's own tallied, with its answer."""
    found = [
        RevokedConnection(name=name, vendor_revocation=record.vendor_revocation)
        for name, record in connections.items()
        if record.owner == row.principal and record.state == "revoked"
    ]
    return dataclasses.replace(row, revoked=[*row.revoked, *found])


async def _connections_named(names: list[str]) -> dict[str, ConnectionFacts]:
    return cast("dict[str, ConnectionFacts]", await _standing(CONNECTION_KIND.key, names))


async def _revocations_found(row: EndRow) -> EndRow:
    """``row`` with each listed connection that stands ``revoked`` tallied with the vendor's answer it keeps."""
    return _with_revoked(row, await _connections_named(_unrevoked(row)))


async def _revoke_connections(row: EndRow, share: SharedPrincipalGuard) -> EndRow:
    """Revoke each listed connection at the vendor first, keeping the vendor's answer on the record.

    The connections are locked, then read, so one that is another's by now, or gone, is left as it is.
    """
    names = _unrevoked(row)
    if not names:
        return row
    await lock_owned_records(share.connection, CONNECTION_KIND.key, names)
    connections = await _connections_named(names)
    row = _with_revoked(row, connections)
    revoked = list(row.revoked)
    for name, record in connections.items():
        if record.owner == row.principal and record.state != "revoked":
            revoked.append(RevokedConnection(name=name, vendor_revocation=await revoke_connection(name)))
    return dataclasses.replace(row, revoked=revoked)


async def _end_sandboxes(row: EndRow, _share: SharedPrincipalGuard) -> EndRow:
    """End the principal's command sandboxes with their disks, whichever stand now; one gone already is done."""
    if row.works_on.sandbox:
        await end_command_sessions(row.principal, cause="its person's account was removed")
    return row


async def _release_shares(row: EndRow, share: SharedPrincipalGuard) -> EndRow:
    """Take the principal out of the named sharees of each listed record, private where it was the only one.

    The records are locked, then read, so each is written from the sharing its owner last gave it, and
    one gone, or that names the principal no more, is released as it stands.
    """
    released = list(row.released)
    for group in row.works_on.release:
        names = _untallied(group, released)
        if not names:
            continue
        write_sharing = instance.app.ownership.registration(group.kind).write_sharing
        if write_sharing is None:
            raise ValueError(f"owned kind {group.kind} lists records by sharee and writes no sharing")
        await lock_owned_records(share.connection, group.kind, names)
        for name, record in (await _standing(group.kind, names)).items():
            if record.names_sharee(row.principal):
                await write_sharing(name, record, record.without_sharee(row.principal).shared_with)
        released = _tallied(released, group.kind, group.noun, names)
    return dataclasses.replace(row, released=released)


async def _removals_found(row: EndRow) -> EndRow:
    """``row`` with each listed record that is gone tallied as removed with the account."""
    removed = list(row.removed_with_account)
    for group in row.works_on.remove:
        names = _untallied(group, removed)
        standing = await _standing(group.kind, names)
        removed = _tallied(removed, group.kind, group.noun, [name for name in names if name not in standing])
    return dataclasses.replace(row, removed_with_account=removed)


def record_removal(kind: str) -> Callable[[str, Sequence[str]], Awaitable[Sequence[str]]]:
    """``kind``'s removal of named records of one owner; a kind that removes none breaks an invariant and raises."""
    remove_with_owner = instance.app.ownership.registration(kind).remove_with_owner
    if remove_with_owner is None:
        raise ValueError(f"owned kind {kind} removes no record with its owner's account")
    return remove_with_owner


async def _tell_kinds(group: RemovedNames, names: list[str], share: SharedPrincipalGuard) -> None:
    """Hand every kind that acts on what an end removed ``group``'s removed records ``names``, with its own lock."""
    removed = RemovedRecords(
        kind=instance.app.ownership.registration(group.kind).kind,
        names=tuple(names),
        served_names=tuple(tool for name in names for tool in group.served_names.get(name, ())),
    )
    for registration in instance.app.ownership.registrations():
        if registration.told is not None:
            await registration.told(removed, partial(lock_owned_records, share.connection, registration.kind.key))


async def _remove_connections(principal: str, names: list[str]) -> list[str]:
    """Remove each connection of ``names`` that is ``principal``'s, already revoked; answer the names gone."""
    leaving = records_to_remove(principal, names, (await _connections_named(names)).items())
    for connection_id, record in leaving.items():
        if record is not None:
            await remove_revoked_connection(connection_id)
    return list(leaving)


async def _remove_kind(row: EndRow, share: SharedPrincipalGuard, *, group: RemovedNames) -> EndRow:
    """Remove the principal's records of one kind the end removes, then hand every kind what was removed.

    The listed records are locked and each transfer of one settled before the removal, so one that is
    another's by now is left as it is. The kind is handed every listed name not tallied: one already
    gone was removed by this step's earlier run, which wrote nothing, and the kind finishes what that
    run left of it; it is handed on with the rest. A session's removal is its holder's: its record
    stands until the holder removes it.
    """
    names = _untallied(group, row.removed_with_account)
    if not names:
        return row
    await lock_owned_records(share.connection, group.kind, names)
    await settle_transfers_on(share.connection, group.kind, names, await _standing(group.kind, names))
    remove = _remove_connections if group.kind == CONNECTION_KIND.key else record_removal(group.kind)
    gone = list(await remove(row.principal, names))
    if not gone:
        return row
    await _tell_kinds(group, gone, share)
    removed = _tallied(row.removed_with_account, group.kind, group.noun, gone)
    return dataclasses.replace(row, removed_with_account=removed)


def _waits_for_a_key(kind: str) -> bool:
    """Whether a record of ``kind`` that names no key fires nothing."""
    return kind in _KEYED_KINDS and access_control_settings().enable


def _with_passed(row: EndRow, group: KindNames, moved: dict[str, OwnedRecord]) -> EndRow:
    """``row`` with ``moved``, records of ``group``'s kind as they stand the administrator's, tallied as passed."""
    keyless = [name for name, record in moved.items() if record.runs_as is None] if _waits_for_a_key(group.kind) else []
    needs_key = [*row.needs_key, *(name for name in keyless if name not in row.needs_key)]
    passed = _tallied(row.passed, group.kind, group.noun, list(moved))
    return dataclasses.replace(row, passed=passed, needs_key=needs_key)


def _pass_found(row: EndRow, record: OwnedRecord) -> bool:
    """Whether the pass's part for ``record`` is done: it is the record's administrator's."""
    return record.owner == row.administrator


async def _passes_found(row: EndRow) -> EndRow:
    """``row`` with each listed record that is the administrator's tallied as passed."""
    if row.administrator == row.principal:
        return row
    for group in row.works_on.passes:
        standing = await _standing(group.kind, _untallied(group, row.passed))
        row = _with_passed(row, group, {name: record for name, record in standing.items() if _pass_found(row, record)})
    return row


async def _pass_things(row: EndRow, share: SharedPrincipalGuard) -> EndRow:
    """Pass each listed shared connection and team thing to the record's administrator as it stands.

    Each kind's listed records are locked, then read once and each transfer of one settled, then the
    end's record is read again, so the pass acts on the claim and the records as an administrator's act
    left them meanwhile.
    """
    if row.administrator == row.principal:
        return row
    locked: dict[str, dict[str, OwnedRecord]] = {}
    for group in row.works_on.passes:
        await lock_owned_records(share.connection, group.kind, group.names)
        locked[group.kind] = await _standing(group.kind, group.names)
        await settle_transfers_on(share.connection, group.kind, group.names, locked[group.kind])
    row = await read_end_on(share.connection, row.id)
    for group in row.works_on.passes:
        registration = instance.app.ownership.registration(group.kind)
        standing = {name: record for name, record in locked[group.kind].items() if name in group.names}
        theirs = [name for name, record in standing.items() if record.owner == row.principal]
        for name in theirs:
            await registration.rewrite_owner(
                OwnerRewrite(
                    name=name,
                    owner=row.administrator,
                    transferred_by=row.performed_by,
                    transferred_at=datetime.now(UTC),
                ),
                standing[name],
            )
        if theirs and _waits_for_a_key(group.kind):
            standing = await _standing(group.kind, group.names)
        moved = {name: record for name, record in standing.items() if name in theirs or _pass_found(row, record)}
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


async def _serve_sessions(session_ids: Sequence[str]) -> None:
    """Try the hold of each session a step wrote a command to, once the step is on record."""
    for session_id in session_ids:
        await hold_and_serve(session_id)


async def _run_steps(end_id: str, holder: str, works_on: WorksOn) -> EndRow | None:
    """Run every step in order; ``None`` where one found the record done or its hold lost."""
    row = await _run_step(end_id, holder, _expire_sessions, done=False)
    if row is None:
        return None
    await _serve_sessions(row.expired)
    for step in (_revoke_connections, _end_sandboxes, _release_shares):
        if await _run_step(end_id, holder, step, done=False) is None:
            return None
    for group in works_on.remove:
        row = await _run_step(end_id, holder, partial(_remove_kind, group=group), done=False)
        if row is None:
            return None
        if group.kind == SESSION_KIND.key:
            await _serve_sessions(
                [name for tally in row.removed_with_account if tally.kind == group.kind for name in tally.names]
            )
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
    if row.done_at is None:
        async with renders_dropped_once():
            stepped = await _run_steps(row.id, holder, row.works_on)
        if stepped is None:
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


__all__ = ["close_open_ends", "complete_end", "record_removal"]
