"""The recovery: the ledger's rows reconciled with the provider's labelled objects, rows first.

The listing names every compute that still stands and nothing else, so a ``running`` row with no
object is a row whose compute is gone; the row carries no liveness of its own. Each case is one act
made under the key's hold:

* a ``creating`` row whose claim is live is left alone (a create in flight on another worker);
* a ``creating`` row whose claim lapsed is removed and its object, where the listing holds one,
  destroyed with the disks kept;
* a ``running`` row's object is the one the listing names by the row's ``object_descriptor`` —
  the compute its last bring-up made; every other object of its key is a leftover;
* a ``running`` row with its object is left alone, and its key's leftovers, where the listing
  holds any, destroyed with the disks kept, under the hold taken on the row;
* a ``running`` row without its object becomes ``asleep`` with ``state_cause`` ``recovered`` and
  ``state_detail`` the finding where its spec is persistent, and is removed where ephemeral (its
  one disk died with it), its key's leftovers destroyed in the same act;
* an object listed under an ``asleep`` row — a compute the row says is stopped — is destroyed with
  its disks kept, under the hold taken on the row; an ``asleep`` row with no object is left alone;
* an object with no row is destroyed with its disks kept, under the hold taken on the bare key.

The rows are listed before the objects, and each act's take is conditional on the row as the row
listing read it — its state, holder and create id — or, for an object whose key it gave no row, on
a key no row holds. A row that moved after the row listing, a create's ``running`` write among
them, is not acted on, so a create in flight is never destroyed as an orphan. A row held over work in
flight, a failed take and an aborted act are left to the walk's next interval.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from tai42_kit.sandbox.claims import Hold, HoldKind, new_token, timeout_ms
from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.key_acts import act_under_take
from tai42_kit.sandbox.ledger import ReleaseMode, SessionRow, TakeOutcome

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import LabelledObject, ManagedSandbox


async def recover_orphans(sandbox: ManagedSandbox) -> list[str]:
    """Walk the rows, then the labelled objects, once; return a descriptor of each act made."""
    rows = {row.workspace_key: row for row in await sandbox.session_ledger.list_rows()}
    objects: dict[str, list[LabelledObject]] = defaultdict(list)
    for obj in await sandbox._list_labelled_objects():
        objects[obj.workspace_key].append(obj)
    return await act_on_each(
        sorted(set(rows) | set(objects)),
        lambda key, acts: _reconcile_key(sandbox, key, rows.get(key), objects.get(key, []), acts),
        label=lambda key: f"the recovery of workspace {key}",
        what="sandbox recovery",
    )


async def _reconcile_key(
    sandbox: ManagedSandbox, key: str, row: SessionRow | None, objects: list[LabelledObject], acts: list[str]
) -> None:
    """Reconcile one workspace key as the row listing read its row."""
    if row is None:
        await _destroy_rowless_objects(sandbox, key, objects, acts)
    elif row.state == "asleep":
        if objects:
            await _destroy_under_the_row(
                sandbox,
                key,
                row,
                objects,
                what=f"the destroy of the objects of {row.id}",
                act=lambda removed: (
                    f"destroyed the object(s) {removed} on workspace {key} under its asleep row {row.id}, disks kept"
                ),
                acts=acts,
            )
    elif row.state == "creating":
        await _remove_lapsed_creating_row(sandbox, key, row, objects, acts)
    else:
        await _reconcile_running_row(sandbox, key, row, objects, acts)


async def _destroy_rowless_objects(
    sandbox: ManagedSandbox, key: str, objects: list[LabelledObject], acts: list[str]
) -> None:
    """Destroy each object of a key no row holds, one act under the hold taken on the bare key."""
    for obj in objects:

        async def _destroy_alone(obj: LabelledObject = obj) -> str | None:
            if not await sandbox._destroy_labelled_object(obj):
                return None
            return f"destroyed the object {obj.descriptor} with no row on workspace {key}, disks kept"

        await _act(sandbox, key, None, _destroy_alone, what=f"the destroy of {obj.descriptor}", mode="keep", acts=acts)


async def _remove_lapsed_creating_row(
    sandbox: ManagedSandbox, key: str, row: SessionRow, objects: list[LabelledObject], acts: list[str]
) -> None:
    """Remove a ``creating`` row whose claim lapsed, its key's objects destroyed with the disks kept."""

    async def _remove() -> str:
        await _destroy_objects(sandbox, objects)
        return f"removed the creating row {row.id} on workspace {key} whose claim lapsed"

    await _act(sandbox, key, row, _remove, what=f"the removal of {row.id}", mode="remove", acts=acts)


async def _reconcile_running_row(
    sandbox: ManagedSandbox, key: str, row: SessionRow, objects: list[LabelledObject], acts: list[str]
) -> None:
    """Destroy a ``running`` row's leftovers; a row whose own object is not listed is slept or removed with them."""
    leftovers = [obj for obj in objects if obj.descriptor != row.object_descriptor]
    if any(obj.descriptor == row.object_descriptor for obj in objects):
        if leftovers:
            await _destroy_under_the_row(
                sandbox,
                key,
                row,
                leftovers,
                what=f"the destroy of the leftovers beside {row.id}",
                act=lambda removed: (
                    f"destroyed the leftover object(s) {removed} on workspace {key} beside its running row "
                    f"{row.id}, disks kept"
                ),
                acts=acts,
            )
        return
    finding = f"the provider lists no object for the running row {row.id} on workspace {key}"
    persistent = row.durability == "persistent"

    async def _end_with_leftovers() -> str:
        await sandbox.held_sessions.end(row.id)
        removed = await _destroy_objects(sandbox, leftovers)
        destroyed = f", destroyed the leftover object(s) {_descriptors(removed)}" if removed else ""
        if persistent:
            return f"{finding}: slept it{destroyed}, its disks kept"
        return f"{finding}: removed it{destroyed}, its one disk gone with its object"

    await _act(
        sandbox,
        key,
        row,
        _end_with_leftovers,
        what=f"the recovery of {row.id}",
        mode="write" if persistent else "remove",
        fields=(
            {"state": "asleep", "holder": None, "state_cause": "recovered", "state_detail": finding}
            if persistent
            else None
        ),
        acts=acts,
    )


async def _act(
    sandbox: ManagedSandbox,
    key: str,
    row: SessionRow | None,
    work: Callable[[], Awaitable[str | None]],
    *,
    what: str,
    mode: ReleaseMode,
    acts: list[str],
    fields: dict[str, object] | None = None,
) -> None:
    """Make one act of the walk under the key's hold, taken on ``row`` as listed (on the bare key where ``None``).

    ``work`` returns the act's text, or ``None`` where it found nothing left to end; only a text is
    appended to ``acts``. A take that does not take — the row moved, a hold is on the key, a row now
    holds a bare key — leaves the key to the next interval.
    """
    ledger = sandbox.session_ledger
    timeout = sandbox.sandbox_settings().create_timeout_seconds
    taken = await ledger.take(
        key, Hold(kind=HoldKind.ACT, token=new_token()), timeout_ms=timeout_ms(timeout), row=row, over=()
    )
    if taken.outcome is not TakeOutcome.TAKEN:
        return
    made = await act_under_take(
        ledger,
        key,
        taken,
        work,
        timeout_seconds=timeout,
        what=what,
        row_id="" if row is None else row.id,
        mode=mode,
        fields=None if fields is None else lambda _: fields,
    )
    if made is not None:
        acts.append(made)


async def _destroy_under_the_row(
    sandbox: ManagedSandbox,
    key: str,
    row: SessionRow,
    objects: list[LabelledObject],
    *,
    what: str,
    act: Callable[[str], str],
    acts: list[str],
) -> None:
    """Destroy ``objects`` with the disks kept, one act under the hold taken on ``row`` as listed.

    The act's text is ``act`` of the descriptors this destroy removed; one that removed none is no act.
    """

    async def _destroy() -> str | None:
        removed = await _destroy_objects(sandbox, objects)
        return act(_descriptors(removed)) if removed else None

    await _act(sandbox, key, row, _destroy, what=what, mode="keep", acts=acts)


def _descriptors(objects: list[LabelledObject]) -> str:
    return ", ".join(obj.descriptor for obj in objects)


async def _destroy_objects(sandbox: ManagedSandbox, objects: list[LabelledObject]) -> list[LabelledObject]:
    """Destroy ``objects`` with the disks kept; return those this call removed."""
    return [obj for obj in objects if await sandbox._destroy_labelled_object(obj)]
