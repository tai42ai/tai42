"""A model call's drive and its pause: the bindings around a drive, its questions, and the pause it ends on.

Around a drive that can pause the resume tool is bound as the run's continuation, so an async ask under it is
recorded to come back through it, with the claims ledger of the chained calls it makes; a run that cannot pause
binds none, shadowing any its caller left bound. A drive that stopped on the pause interrupt has its step indexed and
answers with the platform's sentinel. A drive that raises takes nothing down by itself: the questions its calls stored
of their own, the chained calls it claimed and the step it indexed stand until whoever ends the run ends them, through
:func:`~tai42_skeleton.operations.model_call.pause.takedown.end_left`.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from tai42_contract.interactions import (
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_kit.interactions.park_adoption import chained_park_claims
from tai42_kit.interactions.park_index import step_id

from tai42_skeleton.interactions.ask.park import notify_repark
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL
from tai42_skeleton.operations.model_call.pause.errors import PauseMarkerError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import PAUSE_PAYLOAD_KEY
from tai42_skeleton.operations.model_call.pause.persist import PauseIdentity, persist_pause

logger = logging.getLogger(__name__)


class DriveQuestions:
    """The questions a drive's calls stored of their own, in the order stored."""

    def __init__(self) -> None:
        """Start with none."""
        self._ids: list[str] = []

    def note(self, interaction_ids: Iterable[str]) -> None:
        """Keep each id of a question a call of the drive stored."""
        for interaction_id in interaction_ids:
            if interaction_id not in self._ids:
                self._ids.append(interaction_id)

    def __iter__(self) -> Iterator[str]:
        """Each id kept."""
        return iter(self._ids)


@dataclass(frozen=True)
class PausedStep:
    """A step in the pause index: its thread's key and its id."""

    thread_key: str
    step: str


@dataclass
class DrivePause:
    """What a drive came to of its pause.

    ``step`` is the step it goes to pause on, set before the step is indexed; ``None`` where it came to no pause.
    ``claims`` is each chained call it claimed and has not paused on, with the nested run's deadline.
    """

    step: PausedStep | None = None
    claims: dict[str, datetime | None] = field(default_factory=dict)


async def detach_claims(claims: Mapping[str, datetime | None]) -> None:
    """Detach each chained call of ``claims``, never paused on, so its nested run's end lands on a tombstone.

    A detach that fails is logged as an error and the end it follows stands: a nested run's end that finds no pause is
    the platform's to give up on.
    """
    if not claims:
        return
    try:
        await pause_index().detach(sorted(claims), expiry_ats=claims.values())
    except Exception:
        logger.error(
            "model call: %d chained call(s) its drive left unpaused could not be detached; their nested "
            "runs' ends find no pause until the platform gives up on them",
            len(claims),
            exc_info=True,
        )


@contextlib.asynccontextmanager
async def pause_bindings(can_pause: bool, pause: DrivePause) -> AsyncIterator[None]:
    """Bind the resume continuation where the run can pause, else none, with the drive's claims ledger.

    A drive that ends by no raise has each chained call it claimed and never paused on detached.
    """
    token = set_resume_continuation_tool(MODEL_CALL_RESUME_TOOL if can_pause else None)
    try:
        with chained_park_claims(pause.claims):
            yield
    finally:
        reset_resume_continuation_tool(token)
    await detach_claims(pause.claims)


def _pause_payload(value: Any) -> dict[str, Any]:
    """The pause payload an interrupt's value carries; any other interrupt is none of the model call's."""
    if not (isinstance(value, dict) and PAUSE_PAYLOAD_KEY in value):
        raise PauseMarkerError(f"the model call stopped on an interrupt that is no pause: {value!r}")
    payload = value[PAUSE_PAYLOAD_KEY]
    if not isinstance(payload.get("caller_interaction_ids"), list):
        raise PauseMarkerError("a pause interrupt carries no caller_interaction_ids list")
    return payload


async def pending_pause(
    graph: CompiledStateGraph[Any, Any, Any, Any], config: RunnableConfig, identity: PauseIdentity, pause: DrivePause
) -> SuspendedInteraction | None:
    """Index the step a stopped drive paused on and answer with the sentinel; ``None`` where it did not pause.

    The read is of the thread's latest checkpoint. The step is set on ``pause`` before it is indexed. A holder waiting
    on the call is told the deadline of its pausing again: an ask of the call's tools runs under that tool call's own
    chain routing, so the ask tells the holder nothing.
    """
    configurable = {
        key: value
        for key, value in config.get("configurable", {}).items()
        if key not in ("checkpoint_id", "checkpoint_ns")
    }
    snapshot = await graph.aget_state({**config, "configurable": configurable})
    pending = [(item.id, item.value) for task in snapshot.tasks or () for item in task.interrupts]
    if not pending:
        return None
    parks: list[tuple[str, dict[str, str | None]]] = []
    caller_ids: set[str] = set()
    for interrupt_id, value in pending:
        payload = _pause_payload(value)
        parks.append((interrupt_id, dict(payload["interactions"])))
        caller_ids.update(payload["caller_interaction_ids"])
    step = step_id(interaction_id for _, interactions in parks for interaction_id in interactions)
    pause.step = PausedStep(identity.thread_key, step)
    written = await persist_pause(identity, step, parks)
    ids = sorted(written)
    deadlines = [datetime.fromisoformat(value) for value in written.values() if value is not None]
    expiry_at = max(deadlines) if deadlines else None
    await notify_repark(expiry_at, interaction_id=ids[0])
    return SuspendedInteraction(
        interaction_id=ids[0],
        expiry_at=expiry_at,
        interaction_ids=ids,
        caller_interaction_ids=sorted(caller_ids & set(written)),
    )


__all__ = [
    "DrivePause",
    "DriveQuestions",
    "PausedStep",
    "detach_claims",
    "pause_bindings",
    "pending_pause",
]
