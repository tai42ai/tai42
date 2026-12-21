"""A later call on a busy thread: it goes on only when no drive runs on the thread and no run is paused on it.

A drive that runs is waited for, by its lease. Another run's pause is ended, out loud; the call's own run's is refused.
While the pause index names a step of the thread, each read refuses the call where the step's run is its own, else
does the first of three things that applies, then reads again: the run is taken down where a question of it is still
pending; else the call waits while the platform still holds a park of the run; else the call ends the step itself under
its lease. A step that ended while it was being read is a step that ended. The whole wait ends at the latest one
redelivery horizon after it began, before the call writes anything.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN
from tai42_contract.tools import get_run_delivery_id
from tai42_kit.interactions.park_index import DriveInProgressError

from tai42_skeleton.interactions.kill import kill_run_if_pending
from tai42_skeleton.interactions.parked_runs import open_run_parks
from tai42_skeleton.operations.model_call.errors import OwnRunsPauseError
from tai42_skeleton.operations.model_call.pause.index import pause_index, pause_index_configured
from tai42_skeleton.operations.model_call.pause.takedown import abort_step
from tai42_skeleton.operations.model_call.thread_lease import WaitBound, held_for_drive, refuse_own_calls_thread
from tai42_skeleton.operations.model_call.thread_store import CallThread

#: The cause a question of the waiting run is withdrawn with.
LATER_CALL_CAUSE: Final = "a later call on the thread went on before the answer came"

#: The cause a step the platform holds nothing of is ended with.
UNHELD_STEP_CAUSE: Final = "the platform no longer held this step's run; a later call on the thread went on"

#: What a busy thread's refusal says of it while a run paused on it stands.
PAUSED_STATE: Final = "its paused run is still being resumed"

_READ_INTERVAL_SECONDS: Final = 1.0


async def _end_unheld_step(thread_key: str, step: str, entry: dict | None) -> None:
    """End a step the platform holds nothing of under its lease; nothing where it ended.

    Nothing either while a drive holds it, or a run it alone waited on: the step is then read again.
    """
    index = pause_index()
    lease = index.claim(thread_key, step)
    try:
        await lease.acquire()
    except DriveInProgressError:
        return
    try:
        if await index.read_barrier(thread_key, step) is not None:
            await abort_step(lease, UNHELD_STEP_CAUSE, entry=entry)
    except DriveInProgressError:
        return
    finally:
        await lease.close()


async def _read_once(thread: CallThread, step: str) -> None:
    """Refuse the call where the step is its own run's, else do the first of the three things that applies."""
    index = pause_index()
    barrier = await index.read_barrier(thread.key, step)
    if barrier is None:
        return
    entry = None
    for member in barrier.expected:
        read = await index.read_entry(member)
        if read is not None and index.tombstone_kind(read) == "live":
            entry = read
            break
    run_delivery_id = entry["run_delivery_id"] if entry is not None else None
    if run_delivery_id is not None:
        if run_delivery_id == get_run_delivery_id():
            raise OwnRunsPauseError(thread.spoken_name)
        if await kill_run_if_pending(run_delivery_id, reason=LATER_CALL_CAUSE, terminal=PARK_COMPLETION_WITHDRAWN):
            return
        if await open_run_parks(run_delivery_id):
            return
    await _end_unheld_step(thread.key, step, entry)


async def _step_stands(thread: CallThread) -> bool:
    return pause_index_configured() and bool(await pause_index().live_steps(thread.key))


async def _end_waiting_run(thread: CallThread, bound: WaitBound) -> None:
    """Return once the pause index names no step of ``thread``; past the bound raise the ``409``."""
    if not pause_index_configured():
        return
    while steps := await pause_index().live_steps(thread.key):
        await _read_once(thread, steps[0])
        if not await _step_stands(thread):
            return
        if bound.left <= 0:
            raise bound.refusal(thread, PAUSED_STATE)
        await asyncio.sleep(_READ_INTERVAL_SECONDS)


@asynccontextmanager
async def thread_held_for_call(thread: CallThread | None) -> AsyncIterator[None]:
    """Hold a call's thread for the call's writes and its drive, once the thread is busy with nothing else.

    A call that names no thread, or whose thread is minted for it, waits for nothing and holds nothing.
    """
    if thread is None or thread.minted:
        yield
        return
    refuse_own_calls_thread(thread)
    bound = WaitBound.from_now()
    while True:
        await _end_waiting_run(thread, bound)
        async with held_for_drive(thread, bound):
            # The drive waited for may have paused on the thread: its step is ended without the hold.
            if not await _step_stands(thread):
                yield
                return


__all__ = ["LATER_CALL_CAUSE", "PAUSED_STATE", "UNHELD_STEP_CAUSE", "thread_held_for_call"]
