"""The operator doors over the pending-save outbox: list the outstanding saves, retry or discard a failed one.

A failed save holds its subjects until an operator acts. A retry requeues it and applies its
records at once (its calls follow on the fast path, or the next sweep pass off the serving loop);
a discard drops its unapplied writes and calls for good and releases its subjects. A save awaiting its
reply's outcome is listed with the others and is discarded the same way; it is not failed, so it is
never retried.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from tai42_skeleton.states.outbox.apply import apply_row, run_calls, spawn_tracked
from tai42_skeleton.states.outbox.loud import notify_failed_save
from tai42_skeleton.states.outbox.metrics import outbox_metrics
from tai42_skeleton.states.outbox.models import OutboxRow, PendingSavesFilter
from tai42_skeleton.states.service.base import _StatesServiceBase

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
        """One page newest first (keyset ``before`` an id), and the row counts per status."""
        self._ensure_available()
        rows = await self._store.outbox_page(status=status, limit=limit, before=before)
        counts = {row_status: n for row_status, n, _oldest in await self._store.outbox_status_counts()}
        return rows, counts

    async def get_pending_save(self, row_id: int) -> OutboxRow | None:
        """The pending save ``row_id``, or ``None`` when it does not exist."""
        self._ensure_available()
        return await self._store.outbox_row(row_id)

    async def retry_pending_save(self, row_id: int) -> RetryOutcome:
        """Requeue the failed save ``row_id`` and apply its records now; the save as it stands after.

        Not requeued when it is not failed (or gone); its row is ``None`` once it applied whole.
        """
        from tai42_skeleton.app.instance import on_serving_loop

        self._ensure_available()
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
        """Drop the failed save, or one held for its turn's reply, ``row_id`` for good; ``None`` when neither."""
        self._ensure_available()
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
