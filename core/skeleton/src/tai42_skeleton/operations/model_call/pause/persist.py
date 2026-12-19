"""What a model call's pause records: its identity, and the index entries of a paused step.

One entry per question of the step, keyed by its interaction id (or the chain key of a nested run's pause), and the
step's barrier the answers converge on, written in one transaction. An entry holds the thread's identity, the step and
the interrupt its answer targets, the call's fields the rebuilt loop reads, the chain the run answers to, the door's
caller-ask declaration the run goes on under and the run's identity.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from tai42_contract.interactions import CallerAskLanding, ChainedResume
from tai42_kit.interactions.park_adoption import attach_chained_park, is_chained_park_key
from tai42_kit.interactions.park_index import barrier_ttl_seconds, entry_ttl_seconds, step_id

from tai42_skeleton.operations.model_call.names import pause_thread_key
from tai42_skeleton.operations.model_call.pause.errors import PauseExpiryExceedsRetentionError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.settings.model_call import model_call_settings


@dataclass(frozen=True)
class PauseIdentity:
    """Everything a paused step records to be resumed on any worker.

    ``call`` is the call's fields the rebuilt loop reads, JSON. ``chain`` is the routing of the run that holds this
    one across a chained call, ``None`` where the call is the outermost or its holder bound no chain.
    ``caller_ask_landing`` is the door's declaration the run goes on under. ``retention_bound`` is the latest deadline
    the thread's store can serve, ``None`` for a store kept forever. ``minted`` says the thread was minted for the run.
    """

    provider: str
    stored_name: str
    call: dict[str, Any]
    run_delivery_id: str | None
    chain: ChainedResume | None
    caller_ask_landing: CallerAskLanding | None
    retention_bound: datetime | None
    minted: bool

    @property
    def thread_key(self) -> str:
        """The pause index's key of the thread."""
        return pause_thread_key(self.provider, self.stored_name)


def chain_from_entry(entry: Mapping[str, Any]) -> ChainedResume | None:
    """The chain routing an entry recorded, or ``None`` where the run answers to no chain."""
    chain = entry["chain"]
    if chain is None:
        return None
    return ChainedResume(
        delivery_tool=chain["delivery_tool"], chain_key=chain["chain_key"], asked_by=tuple(chain["asked_by"])
    )


def landing_from_entry(entry: Mapping[str, Any]) -> CallerAskLanding | None:
    """The door's caller-ask declaration an entry recorded, or ``None`` where the door declared nothing."""
    landing = entry["caller_ask_landing"]
    return None if landing is None else CallerAskLanding.model_validate(landing)


def chained_pause_horizon(inherited: str | None, retention_bound: datetime | None) -> str:
    """The deadline a pause on a chained call is recorded under: the nearest of the nested question's, cap, store's.

    Nothing fires at a chained deadline, so an inherited one is clamped, never refused; a nested run that carried none
    takes the cap.
    """
    horizon = datetime.now(UTC) + timedelta(hours=model_call_settings().chained_park_horizon_cap_hours)
    if inherited is not None:
        inherited_at = datetime.fromisoformat(inherited)
        if inherited_at.tzinfo is None:
            inherited_at = inherited_at.replace(tzinfo=UTC)
        horizon = min(horizon, inherited_at)
    if retention_bound is not None:
        horizon = min(horizon, retention_bound)
    return horizon.isoformat()


def _refuse_outliving_questions(retention_bound: datetime | None, deadlines: Mapping[str, str | None]) -> None:
    """Raise for the first question whose deadline the store would not outlive, or with none on a bounded store."""
    if retention_bound is None:
        return
    for interaction_id, expiry in deadlines.items():
        if expiry is None or datetime.fromisoformat(expiry) > retention_bound:
            raise PauseExpiryExceedsRetentionError(interaction_id, expiry, retention_bound)


async def persist_pause(identity: PauseIdentity, parks: list[tuple[str, dict[str, str | None]]]) -> dict[str, Any]:
    """Index a paused step: one entry per question, and the step's barrier; return the deadlines written.

    ``parks`` is each pause interrupt of the step as ``(interrupt_id, {interaction_id: expiry})``. A chained key's
    deadline is clamped (:func:`chained_pause_horizon`); a question the store would not outlive refuses the whole step
    before anything is written. Each chained key written is attached in the drive's claims ledger.
    """
    interrupt_of: dict[str, str] = {}
    deadlines: dict[str, str | None] = {}
    for interrupt_id, interactions in parks:
        for interaction_id, expiry in interactions.items():
            deadlines[interaction_id] = (
                chained_pause_horizon(expiry, identity.retention_bound)
                if is_chained_park_key(interaction_id)
                else expiry
            )
            interrupt_of[interaction_id] = interrupt_id
    _refuse_outliving_questions(identity.retention_bound, deadlines)
    step = step_id(deadlines.keys())
    chain = identity.chain
    entries = {
        interaction_id: {
            "thread_key": identity.thread_key,
            "provider": identity.provider,
            "stored_name": identity.stored_name,
            "superstep_id": step,
            "interrupt_id": interrupt_of[interaction_id],
            "call": identity.call,
            "run_delivery_id": identity.run_delivery_id,
            "chain": None
            if chain is None
            else {"delivery_tool": chain.delivery_tool, "chain_key": chain.chain_key, "asked_by": list(chain.asked_by)},
            "caller_ask_landing": None
            if identity.caller_ask_landing is None
            else identity.caller_ask_landing.model_dump(mode="json"),
            "retention_bound": identity.retention_bound.isoformat() if identity.retention_bound else None,
            "minted": identity.minted,
        }
        for interaction_id in deadlines
    }
    expiries = {key: datetime.fromisoformat(value) if value is not None else None for key, value in deadlines.items()}
    await pause_index().persist(
        thread_id=identity.thread_key,
        step=step,
        entries=entries,
        expected=dict(deadlines),
        entry_ttl={key: entry_ttl_seconds(expiry) for key, expiry in expiries.items()},
        barrier_ttl=barrier_ttl_seconds(expiries.values()),
    )
    for interaction_id in deadlines:
        attach_chained_park(interaction_id)
    return deadlines


__all__ = [
    "PauseIdentity",
    "chain_from_entry",
    "chained_pause_horizon",
    "landing_from_entry",
    "persist_pause",
]
