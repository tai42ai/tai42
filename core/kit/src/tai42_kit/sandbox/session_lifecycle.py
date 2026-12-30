"""The verbs on a session's row once it is created: touch, sleep, destroy, reap, and a kept workspace's removal.

No verb excludes another on a created row: each write goes by the row as it was read. A touch, a
sleep or a destroy that finds it changed starts again from the row as it now is; a reap leaves such
a row to the next one. Each verb that ends a ``running`` row's compute holds its own entry on the row
while it does, for the recovery alone, which would read the compute gone as lost. A ``creating`` row
is its create's: a touch moves its expiry alone, and only a destroy or the recovery ends one, once
the create's claim lapsed. An act that raises leaves the session so that the verb can be run again.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING

from tai42_contract.sandbox import (
    SandboxEphemeralSleepError,
    SandboxError,
    SandboxSessionBeingCreatedError,
    SandboxSessionHasNoTtlError,
    SandboxSessionNotFoundError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.lapsed_create import end_lapsed_create
from tai42_kit.sandbox.ledger import ActOutcome, LapsedTakeOutcome, SessionRow
from tai42_kit.sandbox.provider_seam import ListedCompute, ProviderPrimitives
from tai42_kit.utils.uncancellable_wait import finish_after_failure

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox


async def touch_session(sandbox: ManagedSandbox, session_id: str) -> None:
    """Refresh the row's ``expires_at`` by its TTL, whatever the row's state."""
    while True:
        row = await sandbox.read_session(session_id)
        if row.ttl_seconds is None:
            raise SandboxSessionHasNoTtlError(session_id)
        if await _move_end(sandbox, row, ttl_seconds=row.ttl_seconds):
            return


async def read_session_for_command(sandbox: ManagedSandbox, session_id: str, *, run_seconds: float) -> SessionRow:
    """The session's row, its end moved to its TTL after a command starting now that may run ``run_seconds``.

    A row that is not ``running`` or has no TTL is returned as it is.
    """
    while True:
        row = await sandbox.read_session(session_id)
        if row.state != "running" or row.ttl_seconds is None:
            return row
        if await _move_end(sandbox, row, ttl_seconds=row.ttl_seconds, run_seconds=run_seconds):
            return row


async def _move_end(sandbox: ManagedSandbox, row: SessionRow, *, ttl_seconds: int, run_seconds: float = 0) -> bool:
    """Move the row's end to its TTL after ``run_seconds`` from now; ``False`` where its TTL was written again since."""
    expires_at = (sandbox._now() + timedelta(seconds=run_seconds + ttl_seconds)).isoformat()
    outcome = await sandbox.session_ledger.touch(row, expires_at=expires_at)
    if outcome is ActOutcome.GONE:
        raise SandboxSessionNotFoundError(row.id)
    return outcome is ActOutcome.WRITTEN


async def sleep_session(sandbox: ManagedSandbox, session_id: str) -> None:
    """End the session's compute, its disks kept, and write the row ``asleep``; idempotent on an ``asleep`` row."""
    while True:
        row = await sandbox.read_session(session_id)
        if row.durability == "ephemeral":
            raise SandboxEphemeralSleepError(session_id)
        if row.state == "creating":
            raise SandboxSessionBeingCreatedError(row.workspace_key)
        if row.state == "asleep" or await _sleep_running(sandbox, row) is ActOutcome.WRITTEN:
            return


async def _sleep_running(sandbox: ManagedSandbox, row: SessionRow, *, unless_moved: bool = False) -> ActOutcome:
    """End the compute of the ``running`` ``row`` and write it ``asleep``."""
    return await _end_compute_and_write(
        sandbox,
        row,
        lambda: sandbox.session_ledger.write_asleep(row, cause="sleep"),
        unless_moved=unless_moved,
    )


async def destroy_session(sandbox: ManagedSandbox, session_id: str, remove_workspace: bool = True) -> None:
    """End the session's compute and remove its row; with ``remove_workspace`` a persistent session's disks go too.

    Idempotent on a gone row. A provider that removes no disks refuses such a destroy before
    anything is ended.
    """
    while (row := await sandbox.session_ledger.read_row(session_id)) is not None:
        remove_disks = remove_workspace and row.durability == "persistent"
        if remove_disks and type(sandbox)._remove_disk is ProviderPrimitives._remove_disk:
            raise SandboxVerbNotSupportedError("remove_workspace", type(sandbox).__name__)
        if row.state == "creating":
            ended = await _destroy_lapsed_create(sandbox, row, remove_disks=remove_disks)
        else:
            ended = await _destroy_created(sandbox, row, remove_disks=remove_disks) is ActOutcome.WRITTEN
        if ended:
            return


async def _destroy_created(
    sandbox: ManagedSandbox, row: SessionRow, *, remove_disks: bool, unless_moved: bool = False
) -> ActOutcome:
    """End the compute of the ``running`` or ``asleep`` ``row``, its disks where asked, and remove the row.

    A wake that took the row while its disks were removed is a failure, never a refusal: the disks are gone.
    """
    return await _end_compute_and_write(
        sandbox, row, lambda: _remove_ended(sandbox, row, remove_disks=remove_disks), unless_moved=unless_moved
    )


async def _remove_ended(sandbox: ManagedSandbox, row: SessionRow, *, remove_disks: bool) -> ActOutcome:
    """Remove the row whose compute ended, and its disks where asked."""
    ledger = sandbox.session_ledger
    if not remove_disks:
        return await ledger.remove_ended(row, disks_removed=False)
    await sandbox._remove_disks(row.workspace_key)
    removed = await ledger.remove_ended(row, disks_removed=True)
    if removed is ActOutcome.GONE:
        # A destroy that kept the disks removed the row, and recorded kept the disks removed here.
        await ledger.clear_kept_disks(row.workspace_key)
    elif removed is ActOutcome.CREATING:
        raise SandboxError(
            f"the disks of workspace {row.workspace_key} were removed while its session {row.id} was being woken"
        )
    return removed


async def _destroy_lapsed_create(sandbox: ManagedSandbox, row: SessionRow, *, remove_disks: bool) -> bool:
    """End the create of the ``creating`` ``row`` whose claim lapsed, and remove the row; ``False`` if it moved on.

    A live claim is refused. The row does not record the compute its create made, which the
    provider's listing names by the row's id. A failure leaves the row with its claim lapsed.
    """
    ledger = sandbox.session_ledger

    async def _computes() -> list[ListedCompute]:
        return [
            listed
            for listed in await sandbox._list_objects()
            if isinstance(listed, ListedCompute) and listed.row_id == row.id
        ]

    taken, _ended = await end_lapsed_create(
        sandbox,
        row,
        _computes,
        remove_disks=remove_disks,
        exit_after_failure=lambda claim: ledger.lapse(row.id, claim),
    )
    if taken is LapsedTakeOutcome.LIVE:
        raise SandboxSessionBeingCreatedError(row.workspace_key)
    return taken is LapsedTakeOutcome.TAKEN


async def _end_compute_and_write(
    sandbox: ManagedSandbox,
    row: SessionRow,
    write: Callable[[], Awaitable[ActOutcome]],
    *,
    unless_moved: bool,
) -> ActOutcome:
    """End the compute ``row`` records, its disks kept, then run the verb's write; idempotent where it already ended.

    On a ``running`` row the end first writes its own entry (:meth:`SessionLedger.begin_end`);
    where the row is no longer the row as read, its expiry too with ``unless_moved``, nothing is
    ended, and what was found is returned, else what ``write`` returns. Any answer ``write``
    returns means a state write of the row has removed the entry; on a raise or a cancellation,
    the entry's own write among it, the end ends its entry before the failure is raised, a
    failure to end it noted on it.
    """
    ledger = sandbox.session_ledger
    if row.state != "running":
        return await _end_compute_then(sandbox, row, write)
    timeout_seconds = sandbox.sandbox_settings().create_timeout_seconds
    token = uuid.uuid4().hex
    try:
        begun = await ledger.begin_end(row, token=token, timeout_seconds=timeout_seconds, unless_moved=unless_moved)
        if begun is not ActOutcome.WRITTEN:
            return begun
        return await _end_compute_then(sandbox, row, write)
    except (asyncio.CancelledError, Exception) as failed:
        await finish_after_failure(
            ledger.end_entry(row.id, token),
            failed,
            timeout_seconds=timeout_seconds,
            what=f"the end of {row.id}'s entry",
        )


async def _end_compute_then(
    sandbox: ManagedSandbox, row: SessionRow, write: Callable[[], Awaitable[ActOutcome]]
) -> ActOutcome:
    if row.provider_ref is not None:
        await sandbox._destroy_compute(row.provider_ref)
    return await write()


async def remove_workspace(sandbox: ManagedSandbox, workspace_key: str) -> None:
    """Remove the kept disks of a key no row holds, and their record; idempotent where none stand."""
    holder = await sandbox.session_ledger.read_workspace_row(workspace_key)
    if holder is not None:
        raise SandboxWorkspaceHeldBySessionError(workspace_key, holder.id)
    await sandbox._remove_disks(workspace_key)
    created_since = await sandbox.session_ledger.clear_kept_disks(workspace_key)
    if created_since is not None:
        raise SandboxWorkspaceHeldBySessionError(workspace_key, created_since)


async def reap(sandbox: ManagedSandbox) -> list[str]:
    """Sleep each persistent session and destroy each ephemeral one whose TTL passed; return the ids acted on.

    Only a ``running`` row is acted on. Each is read again just before its compute is ended, and
    ended only while its end is the one read, so a session touched, given a command or ended since
    is left alone.
    """
    return await act_on_each(
        [row for row in await sandbox.session_ledger.list_rows() if _is_expired(sandbox, row)],
        lambda row, reaped: _reap_row(sandbox, row.id, reaped),
        label=lambda row: f"the reap of {row.id} on workspace {row.workspace_key}",
        what="sandbox reap",
    )


def _is_expired(sandbox: ManagedSandbox, row: SessionRow) -> bool:
    expires_at = row.expires_at_datetime()
    return (
        row.state == "running"
        and row.ttl_seconds is not None
        and expires_at is not None
        and expires_at <= sandbox._now()
    )


async def _reap_row(sandbox: ManagedSandbox, session_id: str, reaped: list[str]) -> None:
    row = await sandbox.session_ledger.read_row(session_id)
    if row is None or not _is_expired(sandbox, row):
        return
    if row.durability == "persistent":
        outcome = await _sleep_running(sandbox, row, unless_moved=True)
    else:
        outcome = await _destroy_created(sandbox, row, remove_disks=False, unless_moved=True)
    if outcome is ActOutcome.WRITTEN:
        reaped.append(row.id)
