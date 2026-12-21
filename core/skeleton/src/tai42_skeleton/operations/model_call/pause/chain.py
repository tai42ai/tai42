"""The hidden tool a run nested in a model call fires with its end, under the chain key the call bound.

The model call paused on the call; the nested run's end comes back as the call's result through the same step barrier
every answer resumes through. ``succeeded`` hands the end's value to the model as the tool's value; ``failed`` hands
the delivered failed outcome, rendered whole, as the tool's error. Any other status is the sender's defect and raises.

Under a key the model call released, no call waits: an end is the nested run's own and goes back as that.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    RunEnd,
    RunTerminalFailed,
)
from tai42_contract.tools import TOOL_META_HIDDEN, TOOL_META_PAUSES, TOOL_META_RUN_KIND
from tai42_kit.interactions.outcome_text import failed_outcome_text

from tai42_skeleton.operations.model_call.names import MODEL_CALL_CHAIN_DELIVERY_TOOL, MODEL_CALL_RUN_KIND
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import park_error_answer
from tai42_skeleton.operations.model_call.pause.resume import raise_failed_end, resume_model_call


async def _released(chain_token: str) -> bool:
    """Whether the model call went on without the call it bound ``chain_token`` around."""
    entry = await pause_index().read_entry(chain_token)
    return entry is not None and pause_index().tombstone_kind(entry) == "detached"


def _of_a_released_call(chain_token: str, status: str, result: Any) -> Any:
    """What a delivery under a released key comes to: the nested run's own end, which that key names."""
    if status == PARK_COMPLETION_FAILED:
        raise RunTerminalFailed(dict(result), run_delivery_id=chain_token)
    return RunEnd(run_delivery_id=chain_token, result=result)


async def model_call_deliver_chained(chain_token: str, status: str, result: Any = None) -> Any:
    """Deliver the end of a run nested in a paused model call, as the result of the call it was nested in.

    Args:
        chain_token: The chain key the model call bound around the call.
        status: ``succeeded`` or ``failed``.
        result: The nested run's end: its value, or its failed outcome.
    """
    await tai42_app.interactions.assert_resume_authorized(chain_token)
    if status == PARK_COMPLETION_SUCCEEDED:
        answer: Any = result
    elif status == PARK_COMPLETION_FAILED:
        if not isinstance(result, Mapping):
            raise ValueError(f"a {status} call carries its outcome as a mapping, got {type(result).__name__}")
        answer = park_error_answer(failed_outcome_text(result))
    else:
        raise ValueError(
            f"unknown chain status {status!r}; expected {PARK_COMPLETION_SUCCEEDED!r} or {PARK_COMPLETION_FAILED!r}"
        )
    if await _released(chain_token):
        return _of_a_released_call(chain_token, status, result)
    return raise_failed_end(await resume_model_call(chain_token, answer))


def register_model_call_chain_tool() -> None:
    """Register the hidden chain delivery tool."""
    tai42_app.tools.tool(
        name=MODEL_CALL_CHAIN_DELIVERY_TOOL,
        tags={"model-call"},
        meta={TOOL_META_HIDDEN: True, TOOL_META_PAUSES: True, TOOL_META_RUN_KIND: MODEL_CALL_RUN_KIND},
        force=True,
    )(model_call_deliver_chained)


__all__ = ["model_call_deliver_chained", "register_model_call_chain_tool"]
