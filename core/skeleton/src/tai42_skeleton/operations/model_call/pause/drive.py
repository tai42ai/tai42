"""A model call's drive and its pause: the bindings around a drive, its questions, and the pause it ends on.

Around a drive that can pause the resume tool is bound as the run's continuation, so an async ask under it is
recorded to come back through it, with the claims ledger of the chained calls it makes; a run that cannot pause
binds none, shadowing any its caller left bound. The drive keeps the questions its calls stored of their own; a drive
that ends with neither an answer nor a pause withdraws each it did not pause on. A drive that stopped on the pause
interrupt has its step indexed and answers with the platform's sentinel.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Iterable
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

from tai42_skeleton.interactions.parked_runs import withdraw_left_question
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL
from tai42_skeleton.operations.model_call.pause.errors import PauseMarkerError, PauseNotHostableError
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

    async def withdraw_unpaused(self, paused: Iterable[str] = ()) -> None:
        """Withdraw every question kept that the drive did not pause on; a failed withdrawal is logged as an error.

        A question already answered stays answered; one the store no longer holds is passed over.
        """
        kept = set(paused)
        for interaction_id in self._ids:
            if interaction_id in kept:
                continue
            try:
                await withdraw_left_question(interaction_id)
            except Exception:
                logger.error(
                    "model call: question %s its drive stored and did not pause on could not be withdrawn",
                    interaction_id,
                    exc_info=True,
                )


@contextlib.asynccontextmanager
async def pause_drive(can_pause: bool) -> AsyncIterator[None]:
    """Bind the resume continuation where the run can pause, else none, with the drive's claims ledger.

    On exit each chained call the drive claimed and never paused on is detached, so its nested run's end lands on a
    tombstone; a detach that fails is logged, the drive's own end standing.
    """
    claims: dict[str, datetime | None] = {}
    token = set_resume_continuation_tool(MODEL_CALL_RESUME_TOOL if can_pause else None)
    try:
        with chained_park_claims(claims):
            yield
    finally:
        reset_resume_continuation_tool(token)
        if claims:
            try:
                await pause_index().detach(sorted(claims), expiry_ats=claims.values())
            except Exception:
                logger.error(
                    "model call: %d chained call(s) its drive left unpaused could not be detached; their nested "
                    "runs' ends find no pause until the platform gives up on them",
                    len(claims),
                    exc_info=True,
                )


def _pause_payload(value: Any) -> dict[str, Any]:
    """The pause payload an interrupt's value carries; any other interrupt is none of the model call's."""
    if not (isinstance(value, dict) and PAUSE_PAYLOAD_KEY in value):
        raise PauseMarkerError(f"the model call stopped on an interrupt that is no pause: {value!r}")
    payload = value[PAUSE_PAYLOAD_KEY]
    if not isinstance(payload.get("caller_interaction_ids"), list):
        raise PauseMarkerError("a pause interrupt carries no caller_interaction_ids list")
    return payload


async def pending_pause(
    graph: CompiledStateGraph[Any, Any, Any, Any], config: RunnableConfig, identity: PauseIdentity | None
) -> SuspendedInteraction | None:
    """Index the step a stopped drive paused on and answer with the sentinel; ``None`` where it did not pause.

    The read is of the thread's latest checkpoint. A pause with no identity to record it against raises.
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
    if identity is None:
        raise PauseNotHostableError("a model call stopped on a pause with no pause identity to record it against")
    parks: list[tuple[str, dict[str, str | None]]] = []
    caller_ids: set[str] = set()
    for interrupt_id, value in pending:
        payload = _pause_payload(value)
        parks.append((interrupt_id, dict(payload["interactions"])))
        caller_ids.update(payload["caller_interaction_ids"])
    written = await persist_pause(identity, parks)
    ids = sorted(written)
    deadlines = [datetime.fromisoformat(value) for value in written.values() if value is not None]
    return SuspendedInteraction(
        interaction_id=ids[0],
        expiry_at=max(deadlines) if deadlines else None,
        interaction_ids=ids,
        caller_interaction_ids=sorted(caller_ids & set(written)),
    )


__all__ = ["DriveQuestions", "pause_drive", "pending_pause"]
