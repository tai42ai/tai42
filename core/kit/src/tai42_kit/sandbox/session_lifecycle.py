"""The verbs on a session's row once it is created: touch, sleep, destroy, reap, and a kept workspace's removal.

None of them holds the row. Each reads it, ends the compute the row records, then writes the row on
the condition that its state was not written since that read. A sleep or a destroy whose write finds
the row changed starts again from the row as it now is; a reap leaves such a row to the next one.
An act that raises has not written the row, so the verb can be run again.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from tai42_contract.sandbox import (
    SandboxEphemeralSleepError,
    SandboxSessionBeingCreatedError,
    SandboxSessionHasNoTtlError,
    SandboxSessionNotFoundError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox.claims import Claim, run_under_claim
from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.ledger import ActOutcome, LapsedTakeOutcome, SessionRow
from tai42_kit.sandbox.provider_seam import ListedCompute, ProviderPrimitives

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox


async def touch_session(sandbox: ManagedSandbox, session_id: str) -> None:
    """Refresh the row's ``expires_at`` by its TTL, whatever the row's state."""
    row = await sandbox.read_session(session_id)
    if row.ttl_seconds is None:
        raise SandboxSessionHasNoTtlError(session_id)
    expires_at = (sandbox._now() + timedelta(seconds=row.ttl_seconds)).isoformat()
    if not await sandbox.session_ledger.touch(session_id, expires_at=expires_at):
        raise SandboxSessionNotFoundError(session_id)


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


async def _sleep_running(sandbox: ManagedSandbox, row: SessionRow) -> ActOutcome:
    """End the compute of the ``running`` ``row`` and write it ``asleep``."""
    await _destroy_compute_of(sandbox, row)
    return await sandbox.session_ledger.write_asleep(row.id, cause="sleep", as_read=row)


async def destroy_session(sandbox: ManagedSandbox, session_id: str, remove_workspace: bool = True) -> None:
    """End the session's compute and remove its row; with ``remove_workspace`` a persistent session's disks go too.

    Idempotent on a gone row. A provider that removes no disks refuses such a destroy before
    anything is ended.
    """
    while (row := await sandbox.session_ledger.read_row(session_id)) is not None:
        remove_disks = remove_workspace and row.durability == "persistent"
        if remove_disks and type(sandbox)._remove_disks is ProviderPrimitives._remove_disks:
            raise SandboxVerbNotSupportedError("remove_workspace", type(sandbox).__name__)
        if row.state == "creating":
            ended = await _destroy_lapsed_create(sandbox, row, remove_disks=remove_disks)
        else:
            ended = await _destroy_created(sandbox, row, remove_disks=remove_disks) is ActOutcome.WRITTEN
        if ended:
            return


async def _destroy_created(sandbox: ManagedSandbox, row: SessionRow, *, remove_disks: bool) -> ActOutcome:
    """End the compute of the ``running`` or ``asleep`` ``row``, its disks where asked, and remove the row."""
    await _destroy_compute_of(sandbox, row)
    if remove_disks:
        await sandbox._remove_disks(row.workspace_key)
    return await sandbox.session_ledger.remove_ended(row, disks_removed=remove_disks, as_read=row)


async def _destroy_lapsed_create(sandbox: ManagedSandbox, row: SessionRow, *, remove_disks: bool) -> bool:
    """Take the ``creating`` ``row`` whose claim lapsed, end its computes and remove it; ``False`` if it moved on.

    A live claim is refused. The row does not record the compute its create made, which the
    provider's listing names by the row's id. An end that raises leaves the row to lapse again.
    """
    ledger = sandbox.session_ledger
    claim = Claim.new(sandbox.sandbox_settings().create_timeout_seconds)
    taken = await ledger.take_lapsed_create(row.id, claim)
    if taken is LapsedTakeOutcome.LIVE:
        raise SandboxSessionBeingCreatedError(row.workspace_key)
    if taken is LapsedTakeOutcome.NOT_CREATING:
        return False

    async def _end() -> None:
        for listed in await sandbox._list_objects():
            if isinstance(listed, ListedCompute) and listed.row_id == row.id:
                await sandbox._destroy_compute(listed.provider_ref)
        if remove_disks:
            await sandbox._remove_disks(row.workspace_key)

    await run_under_claim(
        _end,
        claim=claim,
        renew=lambda: ledger.renew(row.id, claim),
        release=lambda _: ledger.remove_claimed(row, claim, disks_removed=remove_disks),
        abort=_leave_to_lapse,
        what=f"the destroy of {row.id}",
    )
    return True


async def _leave_to_lapse() -> None:
    """The claim's exit of a destroy that failed: none, the claim lapses with no renewal."""


async def _destroy_compute_of(sandbox: ManagedSandbox, row: SessionRow) -> None:
    """End the compute ``row`` records, its disks kept; idempotent where it already ended."""
    if row.provider_ref is not None:
        await sandbox._destroy_compute(row.provider_ref)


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

    Only a ``running`` row is acted on. Each is read again just before its compute is ended, so a
    session touched or ended since the walk began is left alone.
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
        outcome = await _sleep_running(sandbox, row)
    else:
        outcome = await _destroy_created(sandbox, row, remove_disks=False)
    if outcome is ActOutcome.WRITTEN:
        reaped.append(row.id)
