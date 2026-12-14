"""The verbs on a session's row once it is created: touch, sleep, destroy, reap, and a kept workspace's removal."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING, overload

from tai42_contract.sandbox import (
    SandboxEphemeralSleepError,
    SandboxSessionHasNoTtlError,
    SandboxSessionNotFoundError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox.claims import HOLD_WAIT_SECONDS, Hold, HoldKind, new_token, timeout_ms
from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.key_acts import act_under_take
from tai42_kit.sandbox.ledger import SessionRow, TakeOutcome, TakeResult
from tai42_kit.sandbox.provider_seam import ProviderPrimitives

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox


async def touch_session(sandbox: ManagedSandbox, session_id: str) -> None:
    """Refresh the row's ``expires_at`` by a write conditional on the row being the ``running`` row read."""
    while True:
        row = await sandbox.session_ledger.read_row(session_id)
        if row is None or row.state != "running":
            raise SandboxSessionNotFoundError(session_id)
        if row.ttl_seconds is None:
            raise SandboxSessionHasNoTtlError(session_id)
        expires_at = (sandbox._now() + timedelta(seconds=row.ttl_seconds)).isoformat()
        answer = await sandbox.session_ledger.refresh(row, state="running", name="expires_at", value=expires_at)
        if answer == "ok":
            return
        if answer == "wait":
            await asyncio.sleep(HOLD_WAIT_SECONDS)
            continue
        raise SandboxSessionNotFoundError(session_id)


@overload
async def _take_row(
    sandbox: ManagedSandbox, session_id: str, *, over: tuple[HoldKind, ...]
) -> tuple[SessionRow, TakeResult] | None: ...


@overload
async def _take_row(
    sandbox: ManagedSandbox, session_id: str, *, over: tuple[HoldKind, ...], when: Callable[[SessionRow], bool]
) -> tuple[SessionRow, TakeResult | None] | None: ...


async def _take_row(
    sandbox: ManagedSandbox,
    session_id: str,
    *,
    over: tuple[HoldKind, ...],
    when: Callable[[SessionRow], bool] | None = None,
) -> tuple[SessionRow, TakeResult | None] | None:
    """Take row ``session_id``'s key over the holds ``over`` names, waiting on any other; ``None`` if gone.

    A row ``when`` refuses is returned untaken.
    """
    timeout = sandbox.sandbox_settings().create_timeout_seconds
    while True:
        row = await sandbox.session_ledger.read_row(session_id)
        if row is None:
            return None
        if when is not None and not when(row):
            return row, None
        hold = Hold(kind=HoldKind.ACT, token=new_token())
        taken = await sandbox.session_ledger.take(
            row.workspace_key, hold, timeout_ms=timeout_ms(timeout), row=row, over=over
        )
        if taken.outcome is TakeOutcome.TAKEN:
            return row, taken
        if taken.outcome is TakeOutcome.HELD:
            await asyncio.sleep(HOLD_WAIT_SECONDS)


async def _take_to_sleep(sandbox: ManagedSandbox, session_id: str) -> tuple[SessionRow, TakeResult] | None:
    """Take a ``running`` persistent row's key to sleep it; ``None`` on an ``asleep`` row, any other refused."""
    while True:
        found = await _take_row(
            sandbox, session_id, over=(), when=lambda row: row.state == "running" and row.durability == "persistent"
        )
        if found is None:
            raise SandboxSessionNotFoundError(session_id)
        row, taken = found
        if taken is not None:
            return row, taken
        if row.durability == "ephemeral":
            raise SandboxEphemeralSleepError(session_id)
        if row.state == "asleep":
            return None
        await asyncio.sleep(HOLD_WAIT_SECONDS)


async def sleep_session(sandbox: ManagedSandbox, session_id: str) -> None:
    """Stop the session's compute under the key's hold and keep its disks; the row becomes ``asleep``.

    Idempotent on an ``asleep`` row; a ``creating`` row is waited on; a gone row and an
    ephemeral session are refused.
    """
    found = await _take_to_sleep(sandbox, session_id)
    if found is None:
        return
    row, taken = found
    await act_under_take(
        sandbox.session_ledger,
        row.workspace_key,
        taken,
        lambda: _destroy_compute_of(sandbox, row),
        timeout_seconds=sandbox.sandbox_settings().create_timeout_seconds,
        what=f"the sleep of {session_id}",
        row_id=row.id,
        mode="write",
        fields=lambda _: {"state": "asleep", "state_cause": "sleep", "state_detail": None},
    )


async def destroy_session(sandbox: ManagedSandbox, session_id: str, remove_workspace: bool = True) -> None:
    """End the session's compute and every exec in it; with ``remove_workspace`` its disks go too.

    Idempotent on an already-gone session. Where the provider's destroy raises the session stays
    live and the error is the caller's.
    """
    found = await _take_row(sandbox, session_id, over=(HoldKind.CREATE,))
    if found is None:
        return
    row, taken = found
    await _destroy_under_take(
        sandbox, row, taken, remove_workspace=remove_workspace, what=f"the destroy of {session_id}"
    )


async def _destroy_under_take(
    sandbox: ManagedSandbox, row: SessionRow, taken: TakeResult, *, remove_workspace: bool, what: str
) -> None:
    """End ``row``'s compute under ``taken`` and remove the row by the release."""
    await act_under_take(
        sandbox.session_ledger,
        row.workspace_key,
        taken,
        lambda: _end_compute(sandbox, row, remove_workspace=remove_workspace),
        timeout_seconds=sandbox.sandbox_settings().create_timeout_seconds,
        what=what,
        row_id=row.id,
        mode="remove",
    )


async def _end_compute(sandbox: ManagedSandbox, row: SessionRow, *, remove_workspace: bool) -> None:
    """End a row's compute; with ``remove_workspace`` a persistent row's disks go too.

    A provider that removes no disks refuses such a destroy before anything is ended.
    """
    removes_disks = remove_workspace and row.durability == "persistent"
    if removes_disks and type(sandbox)._remove_disks is ProviderPrimitives._remove_disks:
        raise SandboxVerbNotSupportedError("remove_workspace", type(sandbox).__name__)
    await _destroy_compute_of(sandbox, row)
    if removes_disks:
        await sandbox._remove_disks(row.workspace_key)


async def _destroy_compute_of(sandbox: ManagedSandbox, row: SessionRow) -> None:
    """End the compute ``row`` records, its disks kept; a row whose create never recorded one has none."""
    if row.provider_ref is not None:
        await sandbox._destroy_compute(row.provider_ref)


async def remove_workspace(sandbox: ManagedSandbox, workspace_key: str) -> None:
    """Remove the kept disks of a key no row holds, under the hold taken on the bare key."""
    timeout = sandbox.sandbox_settings().create_timeout_seconds
    while True:
        hold = Hold(kind=HoldKind.ACT, token=new_token())
        taken = await sandbox.session_ledger.take(
            workspace_key, hold, timeout_ms=timeout_ms(timeout), row=None, over=()
        )
        if taken.outcome is TakeOutcome.TAKEN:
            break
        if taken.outcome is TakeOutcome.ROW:
            row = await sandbox.session_ledger.read_row(taken.replaced)
            if row is not None:
                raise SandboxWorkspaceHeldBySessionError(workspace_key, row.id)
            continue
        await asyncio.sleep(HOLD_WAIT_SECONDS)
    await act_under_take(
        sandbox.session_ledger,
        workspace_key,
        taken,
        lambda: sandbox._remove_disks(workspace_key),
        timeout_seconds=timeout,
        what=f"the removal of workspace {workspace_key}",
        row_id="",
        mode="keep",
    )


async def reap(sandbox: ManagedSandbox) -> list[str]:
    """End every session whose ``ttl_seconds`` is a number and whose ``expires_at`` passed, the disks kept.

    Each row is ended under the key's hold, taken whatever its owner on the condition the row
    still holds the state, holder and ``expires_at`` the reap read — a ``touch`` between keeps
    the row — so two workers' reaps never act twice. A session's own disk goes with its
    compute where the session is ephemeral; a persistent session's disks are kept.
    """
    now = sandbox._now()
    expired = [
        row
        for row in await sandbox.session_ledger.list_rows()
        if row.state != "creating"
        and row.ttl_seconds is not None
        and (expires_at := row.expires_at_datetime()) is not None
        and expires_at <= now
    ]
    return await act_on_each(
        expired,
        lambda row, reaped: _reap_row(sandbox, row, reaped),
        label=lambda row: f"the reap of {row.id} on workspace {row.workspace_key}",
        what="sandbox reap",
    )


async def _reap_row(sandbox: ManagedSandbox, row: SessionRow, reaped: list[str]) -> None:
    """End one expired ``row`` under a take on its read ``expires_at``; a take that does not take skips it."""
    timeout = sandbox.sandbox_settings().create_timeout_seconds
    taken = await sandbox.session_ledger.take(
        row.workspace_key,
        Hold(kind=HoldKind.ACT, token=new_token()),
        timeout_ms=timeout_ms(timeout),
        row=row,
        over=(),
        expires_at=row.expires_at,
        check_expires_at=True,
    )
    if taken.outcome is not TakeOutcome.TAKEN:
        return
    await _destroy_under_take(sandbox, row, taken, remove_workspace=False, what=f"the reap of {row.id}")
    reaped.append(row.id)
