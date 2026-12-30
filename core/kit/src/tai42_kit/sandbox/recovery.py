"""The recovery: the ledger's rows reconciled with the objects the provider lists, rows first.

The listing names every compute that still stands and every environment object, and beside them only
a fallen compute it could not remove, which counts as none; so a ``running`` row no standing compute
names is a row whose compute is gone. Each case is one act:

* a ``creating`` row whose claim is live is left alone, its computes with it; one whose claim lapsed
  is taken, each compute naming it ended, and the row removed, whether or not an end raised;
* a ``running`` row a compute names is left alone, its compute with it; one no compute names becomes
  ``asleep`` with ``state_cause`` ``recovered`` and ``state_detail`` the finding where persistent, and
  is removed where ephemeral, its one disk gone with its compute; one whose compute a verb is ending
  is left alone;
* a compute naming no row, or an ``asleep`` one, is ended;
* an object that carries no row id, made beside a compute, is ended unless a create holds its key;
* an environment no live prepare holds and no ``ready`` row names is removed under its key's claim;
* a fallen compute the listing could not remove is a failed act, left to the next recovery.

Durable disks are kept by every act. The rows are read before the objects, and an act holds only
where its case still stands: a row's is a script conditional on the row as read or on its lapsed
claim, an environment's the take of its key, and a compute's a fresh read of its row, so what was
created since the rows were read is left alone.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.lapsed_create import compute_text, end_lapsed_create, ended_compute_text
from tai42_kit.sandbox.ledger import ActOutcome, LapsedTakeOutcome, SessionRow
from tai42_kit.sandbox.provider_seam import ListedCompute, ListedEnvironment, ProviderObject

if TYPE_CHECKING:
    from tai42_contract.sandbox import SandboxError

    from tai42_kit.sandbox.base import ManagedSandbox

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Case:
    """One case of the recovery: its act, which returns what it did or ``None`` where it left all as it was."""

    label: str
    act: Callable[[], Awaitable[str | None]]


async def recover_orphans(sandbox: ManagedSandbox) -> list[str]:
    """Go once over the rows, then the listed objects; log each act made at warning and return its text."""
    rows = await sandbox.session_ledger.list_rows()
    environments = await sandbox.environment_ledger.list_rows()
    objects = await sandbox._list_objects()
    standing = [obj for obj in objects if obj.removal_failure is None]
    computes = [obj for obj in standing if isinstance(obj, ListedCompute)]
    listed_keys = [obj.cache_key for obj in standing if isinstance(obj, ListedEnvironment)]
    return await act_on_each(
        [
            *_row_cases(sandbox, rows, computes),
            *_compute_cases(sandbox, rows, computes),
            *_environment_cases(
                sandbox,
                ready={row.cache_key for row in environments if row.state == "ready"},
                found=[*(row.cache_key for row in environments if row.state == "preparing"), *listed_keys],
            ),
            *_unremoved_cases(objects),
        ],
        _make,
        label=lambda case: case.label,
        what="sandbox recovery",
    )


async def _make(case: _Case, acts: list[str]) -> None:
    made = await case.act()
    if made is not None:
        logger.warning("sandbox recovery: %s", made)
        acts.append(made)


# -- the rows ----------------------------------------------------------------


def _row_cases(sandbox: ManagedSandbox, rows: list[SessionRow], computes: list[ListedCompute]) -> list[_Case]:
    of_row: defaultdict[str | None, list[ListedCompute]] = defaultdict(list)
    for compute in computes:
        of_row[compute.row_id].append(compute)
    cases: list[_Case] = []
    for row in rows:
        own = of_row.get(row.id, [])
        label = f"the recovery of the {row.state} row {row.id} on workspace {row.workspace_key}"
        if row.state == "creating":
            cases.append(_Case(label, lambda row=row, own=own: _end_lapsed_create(sandbox, row, own)))
        elif row.state == "running" and not own:
            cases.append(_Case(label, lambda row=row: _settle_lost_compute(sandbox, row)))
    return cases


async def _end_lapsed_create(sandbox: ManagedSandbox, row: SessionRow, computes: list[ListedCompute]) -> str | None:
    """End a create whose claim lapsed; its row goes though an end raised, that compute left to the next recovery."""
    removed = f"removed the creating row {row.id} on workspace {row.workspace_key} whose claim lapsed"

    async def _remove_row_all_the_same(claim: Claim) -> None:
        if await sandbox.session_ledger.remove_claimed(row, claim, disks_removed=False):
            logger.warning("sandbox recovery: %s, the end of its computes not finished", removed)

    async def _computes() -> list[ListedCompute]:
        return computes

    taken, ended = await end_lapsed_create(
        sandbox, row, _computes, remove_disks=False, exit_after_failure=_remove_row_all_the_same
    )
    return ", ".join([removed, *ended]) if taken is LapsedTakeOutcome.TAKEN else None


async def _settle_lost_compute(sandbox: ManagedSandbox, row: SessionRow) -> str | None:
    """Write a ``running`` row whose compute is gone ``asleep``, or remove it where its one disk went with it."""
    ledger = sandbox.session_ledger
    finding = f"the provider lists no compute for the running row {row.id} on workspace {row.workspace_key}"
    if row.durability == "persistent":
        outcome = await ledger.write_asleep(row, cause="recovered", detail=finding, unless_ending=True)
        made = f"{finding}: slept it, its disks kept"
    else:
        outcome = await ledger.remove_ended(row, disks_removed=False, unless_ending=True)
        made = f"{finding}: removed it, its one disk gone with its compute"
    return made if outcome is ActOutcome.WRITTEN else None


# -- the computes ------------------------------------------------------------


def _compute_cases(sandbox: ManagedSandbox, rows: list[SessionRow], computes: list[ListedCompute]) -> list[_Case]:
    """The computes that were no ``running`` or ``creating`` row's when the rows were read."""
    holding = {row.id for row in rows if row.state != "asleep"}
    return [
        _Case(f"the end of {compute_text(compute)}", lambda compute=compute: _end_unheld_compute(sandbox, compute))
        for compute in computes
        if compute.row_id not in holding
    ]


async def _end_unheld_compute(sandbox: ManagedSandbox, compute: ListedCompute) -> str | None:
    ledger = sandbox.session_ledger
    if compute.row_id is None:
        row = await ledger.read_workspace_row(compute.workspace_key)
        if row is not None and row.state == "creating":
            return None
        why = "which names no row and whose key no create holds"
    else:
        row = await ledger.read_row(compute.row_id)
        if row is not None and row.state != "asleep":
            return None
        why = f"whose row {compute.row_id} is {'gone' if row is None else 'asleep'}"
    if not await sandbox._destroy_compute(compute.provider_ref):
        return None
    return f"{ended_compute_text(compute)}, {why}"


# -- the environments --------------------------------------------------------


def _environment_cases(sandbox: ManagedSandbox, *, ready: set[str], found: list[str]) -> list[_Case]:
    """One case per key ``found`` on a ``preparing`` row or an object and not ``ready``, whatever its objects."""
    return [
        _Case(
            f"the removal of the prepared environment {cache_key}",
            lambda cache_key=cache_key: _remove_unheld_environment(sandbox, cache_key),
        )
        for cache_key in dict.fromkeys(found)
        if cache_key not in ready
    ]


async def _remove_unheld_environment(sandbox: ManagedSandbox, cache_key: str) -> str | None:
    if not await sandbox.prepared_environments.remove_unheld(sandbox, cache_key):
        return None
    return f"removed the prepared environment {cache_key}, which no prepare holds and no ready row names"


# -- the fallen computes the listing could not remove -------------------------


def _unremoved_cases(objects: list[ProviderObject]) -> list[_Case]:
    return [
        _Case(f"the removal of {_fallen_text(obj)}", lambda failure=failure: _raise(failure))
        for obj in objects
        if (failure := obj.removal_failure) is not None
    ]


def _fallen_text(obj: ProviderObject) -> str:
    if isinstance(obj, ListedEnvironment):
        return f"a compute of the prepared environment {obj.cache_key}"
    return compute_text(obj)


async def _raise(failure: SandboxError) -> None:
    raise failure
