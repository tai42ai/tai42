"""The hidden tool a run nested in a model call fires with its end, under the chain key the call bound.

The model call paused on the call; the nested run's end comes back as the call's result through the same step barrier
every answer resumes through. ``succeeded`` hands the end's value to the model as the tool's value; ``failed`` hands
the delivered failed outcome, rendered whole, as the tool's error; ``reparked`` moves the pause's deadline out to the
nested run's new one and resumes nothing. Any other status is the sender's defect and raises.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_REPARKED,
    PARK_COMPLETION_SUCCEEDED,
    reset_chained_resume,
    set_chained_resume,
)
from tai42_contract.tools import TOOL_META_HIDDEN, TOOL_META_PAUSES, TOOL_META_RUN_KIND
from tai42_kit.interactions.outcome_text import failed_outcome_text

from tai42_skeleton.interactions.ask.park import notify_repark
from tai42_skeleton.operations.model_call.names import MODEL_CALL_CHAIN_DELIVERY_TOOL, MODEL_CALL_RUN_KIND
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import park_error_answer
from tai42_skeleton.operations.model_call.pause.persist import chain_from_entry, chained_pause_horizon
from tai42_skeleton.operations.model_call.pause.resume import as_outcome, resume_model_call

logger = logging.getLogger(__name__)


async def _extend_horizon(chain_token: str, expiry_at: str | None) -> dict[str, Any]:
    """Move a pause on a chained call out to the nested run's new deadline, clamped as the pause's was.

    The holder waiting on this call waits on the same end, so it is told the deadline the pause now stands to.
    """
    index = pause_index()
    entry = await index.read_entry(chain_token)
    if entry is None or index.tombstone_kind(entry) == "resolved":
        return {"status": "not_parked"}
    live = index.tombstone_kind(entry) == "live"
    retention = entry["retention_bound"] if live else None
    horizon = chained_pause_horizon(expiry_at, datetime.fromisoformat(retention) if retention else None)
    deadline = datetime.fromisoformat(horizon)
    if not await index.extend_horizon(chain_token, deadline):
        return {"status": "not_parked"}
    if live:
        holder = set_chained_resume(chain_from_entry(entry))
        try:
            await notify_repark(deadline, interaction_id=chain_token)
        finally:
            reset_chained_resume(holder)
    return {"status": "extended", "expiry_at": horizon}


async def model_call_deliver_chained(
    chain_token: str,
    status: str,
    result: Any = None,
    expiry_at: str | None = None,
) -> Any:
    """Deliver the end of a run nested in a paused model call, as the result of the call it was nested in.

    Args:
        chain_token: The chain key the model call bound around the call.
        status: ``succeeded``, ``failed`` or ``reparked``.
        result: The nested run's end: its value, or its failed outcome.
        expiry_at: On ``reparked``, the nested run's new deadline.
    """
    await tai42_app.interactions.assert_resume_authorized(chain_token)
    if status == PARK_COMPLETION_REPARKED:
        return await _extend_horizon(chain_token, expiry_at)
    if status == PARK_COMPLETION_SUCCEEDED:
        answer: Any = result
    elif status == PARK_COMPLETION_FAILED:
        if not isinstance(result, Mapping):
            raise ValueError(f"a failed end carries its outcome as a mapping, got {type(result).__name__}")
        answer = park_error_answer(failed_outcome_text(result))
    else:
        raise ValueError(
            f"unknown chain status {status!r}; expected one of {PARK_COMPLETION_SUCCEEDED!r}, "
            f"{PARK_COMPLETION_FAILED!r}, {PARK_COMPLETION_REPARKED!r}"
        )
    return as_outcome(await resume_model_call(chain_token, answer), raise_failed=False)


def register_model_call_chain_tool() -> None:
    """Register the hidden chain delivery tool."""
    tai42_app.tools.tool(
        name=MODEL_CALL_CHAIN_DELIVERY_TOOL,
        tags={"model-call"},
        meta={TOOL_META_HIDDEN: True, TOOL_META_PAUSES: True, TOOL_META_RUN_KIND: MODEL_CALL_RUN_KIND},
        force=True,
    )(model_call_deliver_chained)


__all__ = ["model_call_deliver_chained", "register_model_call_chain_tool"]
