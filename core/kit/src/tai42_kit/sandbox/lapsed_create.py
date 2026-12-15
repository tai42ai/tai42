"""The end of a create whose claim lapsed: its row taken, its computes and its disks ended, and the row removed."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

from tai42_kit.sandbox.claims import Claim, run_under_claim
from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.ledger import LapsedTakeOutcome, SessionRow
from tai42_kit.sandbox.provider_seam import ListedCompute

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox


async def end_lapsed_create(
    sandbox: ManagedSandbox,
    row: SessionRow,
    list_computes: Callable[[], Awaitable[Iterable[ListedCompute]]],
    *,
    remove_disks: bool,
    exit_after_failure: Callable[[Claim], Awaitable[object]],
) -> tuple[LapsedTakeOutcome, list[str]]:
    """Take the ``creating`` ``row`` whose claim lapsed, end the computes ``list_computes`` names and remove it.

    Returns what the take found, nothing done where it took nothing, and the text of each compute
    this call ended. The computes are listed under the claim taken, and every one is tried; the
    disks go, where ``remove_disks``, only once every end succeeded. After a failure
    ``exit_after_failure`` of the claim taken decides the row.
    """
    ledger = sandbox.session_ledger
    claim = Claim.new(sandbox.sandbox_settings().create_timeout_seconds)
    taken = await ledger.take_lapsed_create(row.id, claim)
    if taken is not LapsedTakeOutcome.TAKEN:
        return taken, []

    async def _end_one(compute: ListedCompute, ended: list[str]) -> None:
        if await sandbox._destroy_compute(compute.provider_ref):
            ended.append(ended_compute_text(compute))

    async def _end() -> list[str]:
        ended = await act_on_each(
            await list_computes(),
            _end_one,
            label=lambda compute: f"the end of {compute_text(compute)}",
            what=f"the end of {row.id}",
        )
        if remove_disks:
            await sandbox._remove_disks(row.workspace_key)
        return ended

    return taken, await run_under_claim(
        _end,
        claim=claim,
        renew=lambda: ledger.renew(row.id, claim),
        release=lambda _: ledger.remove_claimed(row, claim, disks_removed=remove_disks),
        abort=lambda: exit_after_failure(claim),
        what=f"the end of the lapsed create {row.id}",
    )


def compute_text(compute: ListedCompute) -> str:
    """``compute`` as a log line or an error names it."""
    return f"the compute {json.dumps(compute.provider_ref, sort_keys=True)} on workspace {compute.workspace_key}"


def ended_compute_text(compute: ListedCompute) -> str:
    """The act that ended ``compute``, as a recovery returns and logs it."""
    return f"ended {compute_text(compute)}" + (" with its disks kept" if compute.durability == "persistent" else "")
