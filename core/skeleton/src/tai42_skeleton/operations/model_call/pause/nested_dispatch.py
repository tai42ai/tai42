"""The chain routing a model call binds around each tool call it makes.

Where the run can pause, each call is bound a fresh chain key naming it, the delivery tool that re-enters this run
and the run's own call chain: a nested run that pauses under it keeps its own pause, and the model call pauses on the
call, its nested run's end coming back through the delivery tool as the call's result. Where the run cannot pause,
the routing is cleared, so a nested run captures no stale chain of an outer dispatch and its pause is refused to the
model. The routing stands for the call alone: the model call's own pause captures none.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

from tai42_contract.interactions import (
    ChainedResume,
    get_resume_continuation_tool,
    reset_chained_resume,
    set_chained_resume,
)
from tai42_contract.tools import current_call_chain
from tai42_kit.interactions.park_adoption import new_chained_park_key

from tai42_skeleton.operations.model_call.names import MODEL_CALL_CHAIN_DELIVERY_TOOL, MODEL_CALL_RESUME_TOOL


@contextlib.contextmanager
def chained_tool_call() -> Iterator[None]:
    """Bind the call's chain routing where the model call's resume tool is the bound continuation, else clear it."""
    routing: ChainedResume | None = None
    if get_resume_continuation_tool() == MODEL_CALL_RESUME_TOOL:
        routing = ChainedResume(
            delivery_tool=MODEL_CALL_CHAIN_DELIVERY_TOOL,
            chain_key=new_chained_park_key(),
            asked_by=current_call_chain(),
        )
    token = set_chained_resume(routing)
    try:
        yield
    finally:
        reset_chained_resume(token)


__all__ = ["chained_tool_call"]
