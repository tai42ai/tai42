"""The model call as a park driver: the kit ends, gives up and keeps its steps through it.

The model call owns its own step alone: how its thread is written when the step is ended or given up, the failed end
it is given up with, how long its thread is kept, and the latest deadline its store serves. Who waits for the step,
and telling them, is the kit's.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from tai42_contract.interactions import RunFailed
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure, register_park_driver
from tai42_kit.interactions.park_index import Barrier, DriveLease, ParkIndex

from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL
from tai42_skeleton.operations.model_call.pause.drive import DrivePause
from tai42_skeleton.operations.model_call.pause.errors import PauseEntryNotFoundError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.own_end import settled_end
from tai42_skeleton.operations.model_call.pause.persist import chained_pause_horizon
from tai42_skeleton.operations.model_call.pause.takedown import (
    end_left,
    end_step,
    finish_minted_thread,
    live_entry,
    write_member_ends,
)
from tai42_skeleton.operations.model_call.thread_store import end_retention, keep_thread_until, retention_bound


async def _entry_of(barrier: Barrier) -> dict[str, Any]:
    """An entry of the step of ``barrier``, which its lease holds."""
    entry = await live_entry(barrier)
    if entry is None:
        raise PauseEntryNotFoundError(next(iter(barrier.expected)))
    return entry


class ModelCallDriver:
    """The model call's steps, as the kit reaches them."""

    @property
    def index(self) -> ParkIndex:
        """The model call's pause index."""
        return pause_index()

    @property
    def continuation_tool(self) -> str:
        """The resume tool the model call's questions are stored with."""
        return MODEL_CALL_RESUME_TOOL

    async def end_step(self, lease: DriveLease, barrier: Barrier, reason: str) -> RunFailed:
        """End the step for a run taken down: its thread written with ``reason``; return its aborted end."""
        return await end_step(lease, barrier, reason, entry=await _entry_of(barrier))

    async def give_up_step(self, lease: DriveLease, barrier: Barrier, failure: ParkGiveUpFailure) -> Any:
        """End the step with ``failure``: its thread written with its message; return the run's failed end, settled."""
        entry = await _entry_of(barrier)
        retention = end_retention(entry)
        left = await write_member_ends(lease.thread_id, barrier, failure.message, retention)
        end = await settled_end(entry, barrier, RunFailed(outcome=dict(failure.outcome)))
        await finish_minted_thread(entry, retention)
        await end_left((), DrivePause(), left)
        return end

    async def abort_live_drive(self, entry: Mapping[str, Any], reason: str) -> None:
        """Nothing: a model call's drive takes no request to stop, and the next delivery ends what it leaves."""

    async def keep_thread(self, entry: Mapping[str, Any], until: datetime) -> None:
        """Keep the step's thread until ``until``."""
        await keep_thread_until(entry["provider"], entry["stored_name"], until)

    def horizon_bound(self, entry: Mapping[str, Any]) -> datetime | None:
        """The latest deadline a pause on a chained call of the thread's store may wait to from now."""
        return datetime.fromisoformat(chained_pause_horizon(None, retention_bound(entry["provider"])))


MODEL_CALL_DRIVER = ModelCallDriver()


def register_model_call_driver() -> None:
    """Register the model call's driver with the kit."""
    register_park_driver(MODEL_CALL_DRIVER)


__all__ = ["MODEL_CALL_DRIVER", "ModelCallDriver", "register_model_call_driver"]
