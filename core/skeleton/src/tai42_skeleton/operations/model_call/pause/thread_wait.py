"""A later call on a paused thread: the waiting run ended, out loud, before the call writes anything.

While the pause index names a step of the thread, each read does the first of three things that applies, then reads
again: the run is taken down where a question of it is still pending; else the call waits while the platform still
holds a park of the run; else the call ends the step itself under its lease. The wait ends at the latest one
redelivery horizon after it began.
"""

from __future__ import annotations

import asyncio
from typing import Final

from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN
from tai42_kit.interactions.park_index import DriveInProgressError

from tai42_skeleton.interactions.kill import kill_run_if_pending
from tai42_skeleton.interactions.parked_runs import open_run_parks
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.operations.model_call.errors import ThreadStillResumedError
from tai42_skeleton.operations.model_call.pause.index import pause_index, pause_index_configured
from tai42_skeleton.operations.model_call.pause.takedown import end_step
from tai42_skeleton.operations.model_call.thread_store import CallThread

#: The cause a question of the waiting run is withdrawn with.
LATER_CALL_CAUSE: Final = "a later call on the thread went on before the answer came"

#: The cause a step the platform holds nothing of is ended with.
UNHELD_STEP_CAUSE: Final = "the platform no longer held this step's run; a later call on the thread went on"

_READ_INTERVAL_SECONDS: Final = 1.0


async def _end_unheld_step(thread_key: str, step: str, entry: dict | None) -> bool:
    """End a step the platform holds nothing of under its lease; ``False`` while a drive holds the lease."""
    lease = pause_index().claim(thread_key, step)
    try:
        await lease.acquire()
    except DriveInProgressError:
        return False
    try:
        await end_step(lease, UNHELD_STEP_CAUSE, entry=entry)
    finally:
        await lease.close()
    return True


async def _read_once(thread: CallThread, step: str) -> None:
    """Do, for the step, the first of the three things that applies."""
    index = pause_index()
    barrier = await index.read_barrier(thread.pause_key, step)
    if barrier is None:
        return
    entry = None
    for member in barrier.expected:
        entry = await index.read_entry(member)
        if entry is not None:
            break
    run_delivery_id = entry["run_delivery_id"] if entry is not None else None
    if run_delivery_id is not None:
        if await kill_run_if_pending(run_delivery_id, reason=LATER_CALL_CAUSE, terminal=PARK_COMPLETION_WITHDRAWN):
            return
        if await open_run_parks(run_delivery_id):
            return
    await _end_unheld_step(thread.pause_key, step, entry)


async def end_waiting_run(thread: CallThread) -> None:
    """Return once the pause index names no step of ``thread``; past the redelivery horizon raise the ``409``."""
    if not pause_index_configured():
        return
    horizon = interactions_settings().idle_ttl_seconds
    loop = asyncio.get_running_loop()
    deadline = loop.time() + horizon
    while steps := await pause_index().live_steps(thread.pause_key):
        await _read_once(thread, steps[0])
        if not await pause_index().live_steps(thread.pause_key):
            return
        if loop.time() >= deadline:
            raise ThreadStillResumedError(thread.given or thread.stored_name, horizon)
        await asyncio.sleep(_READ_INTERVAL_SECONDS)


__all__ = ["LATER_CALL_CAUSE", "UNHELD_STEP_CAUSE", "end_waiting_run"]
