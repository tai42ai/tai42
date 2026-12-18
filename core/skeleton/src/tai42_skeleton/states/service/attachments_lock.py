"""The fleet-wide attachments lock, held re-entrantly per task.

Every write that composes a state's effective schema (a re-declare, an attach, an attachment
declarations rewrite, a detach, a template replace) and every door binding save holds ONE fleet-wide
lock, so the base schemas, the stored attachments and the door bindings a write is composed from or
judged against cannot change between its validation and its write. The lock is
a database lock on a connection of its own: a second acquire from the task already holding it would
wait on itself. The task that holds it therefore re-enters as a no-op, and only the outermost hold
takes the database lock.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

from tai42_skeleton.states.service.base import _StatesServiceBase


class _Hold:
    """One outermost hold; ``live`` turns false when it ends, so a task copied out of it re-acquires."""

    live = True


_held: ContextVar[_Hold | None] = ContextVar("tai42_states_attachments_lock_hold", default=None)


class _AttachmentsLockMixin(_StatesServiceBase):
    @asynccontextmanager
    async def attachments_lock(self) -> AsyncIterator[None]:
        """Hold the fleet-wide attachments lock for the body; a nested hold in the same task is a no-op.

        A task started inside the hold inherits its context: while the hold lasts it re-enters (it
        runs for the holder, which may be awaiting it); once the hold ended it acquires afresh.
        """
        hold = _held.get()
        if hold is not None and hold.live:
            yield
            return
        async with self._store.attachments_lock():
            hold = _Hold()
            token = _held.set(hold)
            try:
                yield
            finally:
                hold.live = False
                _held.reset(token)
