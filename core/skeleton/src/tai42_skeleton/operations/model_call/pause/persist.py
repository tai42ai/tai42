"""What a model call's pause records: its identity, and the index entries of a paused step.

One entry per question of the step, keyed by its interaction id (or the chain key of a nested run's pause), and the
step's barrier the answers converge on, written in one transaction. An entry holds the thread's identity, the step and
the interrupt its answer targets, the call's fields the rebuilt loop reads, the chain key the call was dispatched under,
the run its questions are stored under and its own run's end record. Who waits for the step's end is the index's.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import RunEndRecord
from tai42_kit.interactions.park_adoption import attach_chained_park, is_chained_park_key
from tai42_kit.interactions.park_index import (
    ReplacedStep,
    StepFields,
    Waiter,
    barrier_ttl_seconds,
)
from tai42_kit.interactions.park_waited import waited_deadline, waited_step

from tai42_skeleton.operations.model_call.names import thread_key
from tai42_skeleton.operations.model_call.pause.errors import PauseExpiryExceedsRetentionError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.presets.secret_refs import SecretPlace
from tai42_skeleton.settings.model_call import model_call_settings


@dataclass(frozen=True)
class PauseIdentity:
    """What a step pauses as: what it records to be resumed on any worker, and how long its questions may wait.

    ``call`` is the call's fields the rebuilt loop reads, JSON, with ``None`` in each secret's place; ``secrets`` are
    those places, each with the reference the secret is read by again, never its value. ``requests_made`` are the model
    requests the call's drives made so far. ``run_delivery_id`` is the run its questions are stored
    under, ``end_record`` what the end of the call's own run is settled by. ``dispatched_under`` is the chain key the
    call was dispatched under, whoever waits for it since: the output stages of the presets it was dispatched through
    are kept for that key. ``retention_bound`` is the latest deadline a pause taken now on the thread's store can serve,
    ``None`` for a store kept forever, and is recorded nowhere. ``minted`` says the thread was minted for the run.
    """

    provider: str
    stored_name: str
    call: dict[str, Any]
    secrets: list[SecretPlace]
    requests_made: int
    run_delivery_id: str | None
    end_record: RunEndRecord
    dispatched_under: str | None
    retention_bound: datetime | None
    minted: bool

    @property
    def thread_key(self) -> str:
        """The pause index's key of the thread."""
        return thread_key(self.provider, self.stored_name)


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


def pause_deadlines(identity: PauseIdentity, parks: list[tuple[str, dict[str, str | None]]]) -> dict[str, str | None]:
    """The deadline each question of a step is recorded under; a question the store would not outlive refuses the step.

    ``parks`` is each pause interrupt of the step as ``(interrupt_id, {interaction_id: expiry})``. A chained key's
    deadline is clamped (:func:`chained_pause_horizon`).
    """
    deadlines = {
        interaction_id: chained_pause_horizon(expiry, identity.retention_bound)
        if is_chained_park_key(interaction_id)
        else expiry
        for _interrupt_id, interactions in parks
        for interaction_id, expiry in interactions.items()
    }
    _refuse_outliving_questions(identity.retention_bound, deadlines)
    return deadlines


async def _behind_calls(
    identity: PauseIdentity, expiries: dict[str, datetime | None], own_steps: set[tuple[str, str]]
) -> tuple[StepFields, ...]:
    """Take the deadline of each chained call a pause waits on from the step it waits for, the store's bound its latest.

    A step of this index is read as the pause is written: each such is returned. One of another index is read here,
    into ``expiries``. A call with no step standing keeps the deadline it was given.
    """
    index = pause_index()
    bound = datetime.fromisoformat(chained_pause_horizon(None, identity.retention_bound))
    read_in_the_write = []
    for key, given in expiries.items():
        waited = await waited_step(key) if is_chained_park_key(key) else None
        if waited is None or (waited.index is index and (waited.thread_id, waited.step) in own_steps):
            continue
        if waited.index is index:
            read_in_the_write.append(
                StepFields(waited.thread_id, waited.step, {}, must_stand=False, deadline_for=key, at_most=bound)
            )
            continue
        deadline = await waited_deadline(key, given)
        expiries[key] = bound if deadline is None else min(deadline, bound)
    return tuple(read_in_the_write)


async def persist_pause(
    identity: PauseIdentity,
    step: str,
    parks: list[tuple[str, dict[str, str | None]]],
    deadlines: dict[str, str | None],
    *,
    waiter: Waiter | None,
    replaces: ReplacedStep | None,
) -> None:
    """Index the paused step ``step``: one entry per question under its ``deadlines``, and the step's barrier.

    ``waiter`` is the run that waits for the step's end; ``replaces`` the step the run leaves for this one, whose
    waiters this one takes. The call passes the questions of every run it waits for to its caller.
    Each chained key written is attached in the drive's claims ledger. What the unit of work the call runs under has
    staged is saved first: once the step is indexed it can be answered, and what is written from then on orders after.

    Raises:
        LeaseLostError: The lease of ``replaces`` no longer holds its step.
    """
    await tai42_app.states.save_staged()
    interrupt_of = {
        interaction_id: interrupt_id for interrupt_id, interactions in parks for interaction_id in interactions
    }
    entries = {
        interaction_id: {
            "thread_key": identity.thread_key,
            "provider": identity.provider,
            "stored_name": identity.stored_name,
            "superstep_id": step,
            "interrupt_id": interrupt_of[interaction_id],
            "call": identity.call,
            "secrets": identity.secrets,
            "requests_made": identity.requests_made,
            "run_delivery_id": identity.run_delivery_id,
            "end_record": identity.end_record.model_dump(mode="json"),
            "dispatched_under": identity.dispatched_under,
            "minted": identity.minted,
        }
        for interaction_id in deadlines
    }
    expiries = {key: datetime.fromisoformat(value) if value is not None else None for key, value in deadlines.items()}
    own_steps = {(identity.thread_key, step)}
    if replaces is not None:
        own_steps.add((replaces.lease.thread_id, replaces.lease.step))
    waited_for = await _behind_calls(identity, expiries, own_steps)
    # The step reads every entry at its last answer, however long before that one's own deadline passed.
    held_for = barrier_ttl_seconds(expiries.values())
    await pause_index().persist(
        thread_id=identity.thread_key,
        step=step,
        entries=entries,
        expected=dict.fromkeys(deadlines),
        deadlines=expiries,
        entry_ttl=dict.fromkeys(expiries, held_for),
        barrier_ttl=held_for,
        replaces=replaces,
        waiter=waiter,
        under=identity.dispatched_under,
        other_steps=waited_for,
        hands_on=[key for key in deadlines if is_chained_park_key(key)],
    )
    for interaction_id in deadlines:
        attach_chained_park(interaction_id)


__all__ = [
    "PauseIdentity",
    "chained_pause_horizon",
    "pause_deadlines",
    "persist_pause",
]
