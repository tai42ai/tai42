"""Fixture continuation + target tools for the shared visit's inline-resume drive tests.

``resume_tool`` is a REAL registered continuation face the visit drives through ``run_tool``: it
branches on the answer inside its ``ask_result`` to return each outcome shape a driver can produce (a terminal
result (a null one included), a re-park sentinel, a ``ResumeBuffered`` partial, a ``RunTerminalFailed`` terminal, or a
plain raise), and records whether an ambient door ``ToolInvocation`` binding was present when it
ran (it must NOT be — the visit binds a door only around a START) and the state context it ran
under. ``extras_target`` declares one extras key so the undeclared-extras pre-check has a target to
check against.
"""

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    ResumeBuffered,
    ResumeHandedOff,
    RunTerminalFailed,
    SuspendedInteraction,
    get_resume_continuation_tool,
)
from tai42_contract.tools import TOOL_META_PAUSES, current_tool_invocation


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
async def resume_tool(interaction_id: str, ask_result: Any, answered_by: str) -> Any:
    """A continuation face: branch on the answer to return each outcome shape a driver produces.

    ``ask_result`` is the ``AskAnswer`` JSON; on an expiry its answer is the expiry marker.

    A terminal result records whether an ambient door ``ToolInvocation`` binding was present when it
    ran (``door_binding_present``), so a test asserts a resume continuation ran WITHOUT the door's
    state binding (the visit binds a door only around a START), and the state context it ran under
    (``state_context_received``).
    """
    invocation = current_tool_invocation()
    context = tai42_app.states.context()
    door_binding_present = invocation is not None and invocation.state_binding is not None
    answer = ask_result["answer"]
    kind = answer.get("kind") if isinstance(answer, dict) else None
    if kind == "repark_user":
        return SuspendedInteraction(
            interaction_id=answer["new_id"], resume_owner=get_resume_continuation_tool(), caller_interaction_ids=[]
        )
    if kind == "repark_caller":
        return SuspendedInteraction(
            interaction_id=answer["new_id"],
            interaction_ids=[answer["new_id"]],
            caller_interaction_ids=[answer["new_id"]],
            resume_owner=get_resume_continuation_tool(),
        )
    if kind == "buffered":
        return ResumeBuffered(
            remaining_ids=answer["remaining"], resume_owner=answer.get("owner"), expiry_at=answer.get("expiry_at")
        )
    if kind == "handed_off":
        return ResumeHandedOff()
    if kind == "park_failed":
        raise RunTerminalFailed({"status": "failed", "reason": answer.get("reason", "aborted")})
    if kind == "boom":
        raise RuntimeError("resume drive blew up")
    if kind == "null":
        return None
    if kind == "outcome_context":
        return _outcome_context()
    return {
        "status": "success",
        "value": answer.get("value") if isinstance(answer, dict) else answer,
        "door_binding_present": door_binding_present,
        # The exact answer the continuation received, so a test can assert the resume
        # delivered the EFFECTIVE answer (a FORM's conditionally-hidden fields dropped).
        "answer_received": answer,
        # The whole ``ask_result``: the answer with its quoted message and params.
        "ask_result_received": ask_result,
        "state_context_received": context.model_dump(mode="json") if context is not None else None,
    }


def _outcome_context() -> dict[str, Any]:
    """Where the drive holds an outcome-keyed write, and the context a re-park of it would record.

    Reads both through the platform's own seams: the outcome hold's turn gate (which refuses off a
    conversation turn) and the park's capture of the ambient state context.
    """
    from tai42_contract.interactions import current_run_door

    from tai42_skeleton.states.service.outcome_hold import _turn_context

    held, turn_id = _turn_context("write")
    door = current_run_door()
    repark = None if door is None else door.state_context
    return {
        "status": "success",
        "held_turn": turn_id,
        "held_door": held.door,
        "repark_context": repark.model_dump(mode="json") if repark is not None else None,
    }


@tai42_app.tools.tool(extras_keys=frozenset({"declared"}))
async def extras_target(x: int = 0) -> dict[str, Any]:
    """A target that declares the extras key ``declared`` (for the undeclared-extras pre-check)."""
    return {"x": x, "extras": dict(tai42_app.tools.extras())}
