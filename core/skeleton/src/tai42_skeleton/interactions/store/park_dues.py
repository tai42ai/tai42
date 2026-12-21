"""What the machinery owes a park, after its record is written: the deadline's moves, the retries and the clears.

A park's continuation-due record (its resume, then its give-up) or its kill-due record stands, with the
park in its run's index, until the park's end is delivered. The record's deadline moves only where an
attempt met a live drive; the give-up stage opens once past the resume's deadline; a dead letter that
raised makes its record due at once; the clear deletes the record and takes the park out of its run's
index in one script.
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import cast

from redis.asyncio import Redis
from redis.exceptions import WatchError

from . import records, scripts, ttl
from .records import ContinuationDue, KillDue
from .writes_base import _StoreWritesBase


class _StoreParkDues(_StoreWritesBase):
    """The continuation-due and kill-due records' deadline moves, give-up opening, immediate retries and clears."""

    async def clear_continuation_due(self, r: Redis, interaction_id: str) -> None:
        """Delete the continuation-due record and its due-index and run-index members once the park's end is delivered.

        A no-op on an already-cleared record (a redelivery the original fire raced to completion).
        """
        await self._clear_park_due(
            r, self.continuation_due_key(interaction_id), self.continuation_due_index_key, interaction_id
        )

    async def clear_kill_due(self, r: Redis, interaction_id: str) -> None:
        """Delete the kill-due record, its due-index member and its run-index member once the kill completed.

        A no-op on an already-cleared record (a redelivery the original kill raced to completion).
        """
        await self._clear_park_due(r, self.kill_due_key(interaction_id), self.kill_due_index_key, interaction_id)

    async def _clear_park_due(self, r: Redis, record_key: str, index_key: str, interaction_id: str) -> None:
        """Delete ``record_key`` and ``interaction_id``'s members of ``index_key`` and of the record's run index.

        One script reads the record's ``run_delivery_id`` and deletes, so the run-index member leaves only
        with the record it was read off. redis-py's async ``eval`` stub types a non-awaitable return; it is
        awaitable at runtime.
        """
        await cast(
            "Awaitable[int]",
            r.eval(
                scripts._PARK_DUE_CLEAR_LUA,
                2,
                record_key,
                index_key,
                interaction_id,
                self.run_parks_key(""),
            ),
        )

    async def open_continuation_giveup(self, r: Redis, interaction_id: str, next_attempt_at_ms: int) -> bool:
        """Open the continuation-due record's give-up stage, once: ``giveup_since`` now, ``attempts`` 0.

        The record's next attempt is set to ``next_attempt_at_ms``, so the give-up's backoff restarts
        at its base. ``False``, nothing written, where the record is gone or its give-up already open.
        """
        record_key = self.continuation_due_key(interaction_id)
        async with r.pipeline() as pipe:
            while True:
                try:
                    await pipe.watch(record_key)
                    stands = await pipe.exists(record_key)
                    giveup_since = await cast("Awaitable[str | bytes | None]", pipe.hget(record_key, "giveup_since"))
                    if not stands or giveup_since is not None:
                        await pipe.reset()
                        return False
                    pipe.multi()
                    pipe.hset(record_key, mapping={"giveup_since": str(ttl.now_ms()), "attempts": "0"})
                    pipe.zadd(self.continuation_due_index_key, {interaction_id: next_attempt_at_ms})
                    await pipe.execute()
                except WatchError:
                    continue
                else:
                    return True

    async def mark_drive_alive(self, r: Redis, due: ContinuationDue | KillDue, horizon: int) -> bool:
        """Move ``due``'s deadline to one ``horizon`` (seconds) from now: an attempt on it met a live drive.

        ``False``, nothing written, where the record no longer stands.
        """
        if isinstance(due, KillDue):
            return await self._move_deadline(
                r,
                self.kill_due_key(due.interaction_id),
                records.KILL_DUE_TTL_HORIZONS,
                due.run_delivery_id,
                horizon,
                of_kill=True,
            )
        return await self.mark_resume_drive_alive(r, due.interaction_id, due.run_delivery_id, horizon)

    async def mark_resume_drive_alive(
        self, r: Redis, interaction_id: str, run_delivery_id: str | None, horizon: int
    ) -> bool:
        """Move the deadline of ``interaction_id``'s continuation-due record to one ``horizon`` (seconds) from now.

        ``False``, nothing written, where the record no longer stands.
        """
        return await self._move_deadline(
            r,
            self.continuation_due_key(interaction_id),
            records.CONTINUATION_DUE_TTL_HORIZONS,
            run_delivery_id,
            horizon,
            of_kill=False,
        )

    async def _move_deadline(
        self, r: Redis, record_key: str, ttl_horizons: int, run_delivery_id: str | None, horizon: int, *, of_kill: bool
    ) -> bool:
        """Move the deadline of the owed record at ``record_key`` to one ``horizon`` (seconds) from now.

        One write for either record: ``deadline_ms`` now plus the horizon, ``giveup_since`` dropped, the
        record's TTL refreshed to its backstop of ``ttl_horizons`` and the run index's set or extended to
        it and, for a kill-due record (``of_kill``), the run's taken-down mark's extended to it.
        ``False``, nothing written, where the record no longer stands.
        """
        async with r.pipeline() as pipe:
            while True:
                try:
                    await pipe.watch(record_key)
                    if not await pipe.exists(record_key):
                        await pipe.reset()
                        return False
                    deadline_ms, record_ttl = ttl.owed_record_timing(horizon, ttl_horizons)
                    pipe.multi()
                    pipe.hset(record_key, "deadline_ms", str(deadline_ms))
                    pipe.hdel(record_key, "giveup_since")
                    pipe.expire(record_key, record_ttl)
                    if run_delivery_id is not None:
                        self._queue_run_index_extend(pipe, run_delivery_id, record_ttl)
                        if of_kill:
                            pipe.expire(self.run_killed_key(run_delivery_id), record_ttl, gt=True)
                    await pipe.execute()
                except WatchError:
                    continue
                else:
                    return True

    async def make_owed_record_due_now(self, r: Redis, due: ContinuationDue | KillDue) -> None:
        """Make ``due``'s record due at once in its due index; a member already cleared is never re-added."""
        if isinstance(due, KillDue):
            await r.zadd(self.kill_due_index_key, {due.interaction_id: ttl.now_ms()}, xx=True)
        else:
            await self.make_resume_due_now(r, due.interaction_id)

    async def make_resume_due_now(self, r: Redis, interaction_id: str) -> None:
        """Make ``interaction_id``'s continuation-due record due at once; one already cleared is never re-added."""
        await r.zadd(self.continuation_due_index_key, {interaction_id: ttl.now_ms()}, xx=True)
