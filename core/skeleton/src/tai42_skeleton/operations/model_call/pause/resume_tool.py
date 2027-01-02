"""The model call's hidden resume tool: what an answer to a paused model call's question fires.

Refused to any call but the platform's own, it buffers the answer and drives the step at the last.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.tools import TOOL_META_HIDDEN, TOOL_META_PAUSES, TOOL_META_RUN_KIND

from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL, MODEL_CALL_RUN_KIND
from tai42_skeleton.operations.model_call.pause.resume import raise_failed_end, resume_model_call

#: The tool face's declarations of the resume tool.
RESUME_TOOL_META = {TOOL_META_HIDDEN: True, TOOL_META_PAUSES: True, TOOL_META_RUN_KIND: MODEL_CALL_RUN_KIND}


async def model_call_resume(interaction_id: str, ask_result: Any, answered_by: str) -> Any:  # noqa: ARG001 - the platform passes ``answered_by`` by name to every resume tool
    """Resume a paused model call with the answer to one of its questions.

    Args:
        interaction_id: The question answered.
        ask_result: The answer, as a waiting ``ask`` would have returned it.
        answered_by: Who resolved the question; the run goes on the same whoever it was.
    """
    await tai42_app.interactions.assert_resume_authorized(interaction_id)
    return raise_failed_end(await resume_model_call(interaction_id, ask_result))


def register_model_call_resume_tool() -> None:
    """Register the hidden resume tool."""
    tai42_app.tools.tool(name=MODEL_CALL_RESUME_TOOL, tags={"model-call"}, meta=RESUME_TOOL_META, force=True)(
        model_call_resume
    )


__all__ = ["RESUME_TOOL_META", "model_call_resume", "register_model_call_resume_tool"]
