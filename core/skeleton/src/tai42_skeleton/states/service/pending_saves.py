"""The operator doors over the pending-save outbox: list the outstanding saves, retry or discard a failed one.

A failed save holds its subjects until an operator acts. A retry requeues it and applies its
records at once (its calls follow on the fast path, or the next sweep pass off the serving loop);
a discard drops its unapplied writes and calls for good and releases its subjects. A save awaiting its
reply's outcome is listed with the others and is discarded the same way; it is not failed, so it is
never retried.

A save names states that stand: each door asks the use of every one, and a save that names none is of who acts as
every owner alone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError

from tai42_skeleton.ownership.check import acts_as_every_owner, records_permitting
from tai42_skeleton.states.gone_state import gone_state
from tai42_skeleton.states.outbox.apply import apply_row, run_calls
from tai42_skeleton.states.outbox.loud import notify_failed_save
from tai42_skeleton.states.outbox.metrics import outbox_metrics
from tai42_skeleton.states.outbox.models import OutboxRow, PendingSavesFilter
from tai42_skeleton.states.outbox.tasks import spawn_tracked
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.gate import ask_attached_templates

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RetryOutcome:
    """A retry's result.

    ``requeued`` is false when the save was not failed; ``row`` is ``None`` once it applied whole.
    """

    requeued: bool
    row: OutboxRow | None


class _PendingSavesMixin(_StatesServiceBase):
    async def list_pending_saves(
        self, *, status: PendingSavesFilter | None, limit: int, before: int | None
    ) -> tuple[list[OutboxRow], dict[str, int]]:
        """One page newest first (keyset ``before`` an id), and the row counts per status.

        Of the saves whose every state the acting principal may use; one of no state is of who acts as every owner.
        """
        self._ensure_available()
        states = None
        if not acts_as_every_owner():
            usable = await records_permitting(await self._store.list_declaration_ownership(), OwnershipAct.USE)
            states = [name for name, _ownership in usable]
        rows = await self._store.outbox_page(status=status, limit=limit, before=before, states=states)
        statuses = await self._store.outbox_status_counts(states=states)
        return rows, {row_status: n for row_status, n, _oldest in statuses}

    async def get_pending_save(self, row_id: int) -> OutboxRow | None:
        """The pending save ``row_id``, once the use of its states is asked.

        ``None`` for one that names a state out of reach, or no state where the acting principal does not act as
        every owner, as for one that does not exist.
        """
        self._ensure_available()
        row = await self._store.outbox_row(row_id)
        if row is None or not (row.states or acts_as_every_owner()):
            return None
        try:
            for state in row.states:
                await self._asked_scalars(state, OwnershipAct.USE)
        except RecordOutOfReachError:
            return None
        return row

    async def retry_pending_save(self, row_id: int) -> RetryOutcome:
        """Requeue the failed save ``row_id`` and apply its records now; the save as it stands after.

        Asks the use of its states, and of their templates of their owners. Not requeued when it is not failed
        (or gone); its row is ``None`` once it applied whole.
        """
        from tai42_skeleton.app.instance import on_serving_loop

        row = await self.get_pending_save(row_id)
        if row is None:
            return RetryOutcome(requeued=False, row=None)
        for state in row.states:
            entry = await self._catalog.catalog_entry(state)
            if entry is None:
                raise gone_state(state)
            await ask_attached_templates(entry)
        requeued = await self._store.outbox_requeue_failed(row_id)
        if requeued is None:
            return RetryOutcome(requeued=False, row=None)
        outbox_metrics().retried.inc()
        logger.info("states outbox: pending save %s requeued by an operator retry", row_id)
        if requeued.status == "pending":
            await apply_row(self, row_id)
        current = await self._store.outbox_row(row_id)
        if current is not None and current.status == "calls" and on_serving_loop():
            spawn_tracked(run_calls(self, row_id), name=f"tai-states-outbox-retry-{row_id}")
        return RetryOutcome(requeued=True, row=current)

    async def discard_pending_save(self, row_id: int, *, principal: str | None) -> OutboxRow | None:
        """Drop the failed save, or one held for its turn's reply, ``row_id`` for good; ``None`` when neither.

        Asks the use of its states.
        """
        if await self.get_pending_save(row_id) is None:
            return None
        discarded = await self._store.outbox_discard(row_id)
        if discarded is None:
            return None
        outbox_metrics().discarded.inc()
        logger.warning("states outbox: pending save %s discarded by %s", row_id, principal or "-")
        await notify_failed_save(
            f"Pending state save {row_id} was discarded: "
            "what it had not applied is dropped, records already applied stay.",
            save_id=row_id,
            run_id=discarded.run_id,
        )
        return discarded
