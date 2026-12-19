"""One drive of a model call's loop: its first run or its resume, to an answer, a pause or a refusal.

The loop is the kit's, with the pause's hook first where the run can pause. A drive that ends with neither an answer
nor a pause leaves no question and no pause of its own, and ends with the refusal its cause maps to; a cause no
refusal names propagates as it is.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.messages import BaseMessage, ToolMessage
from pydantic_core import to_jsonable_python
from tai42_contract.interactions import (
    CallerAskNoLanding,
    SuspendedInteraction,
    door_caller_ask_landing,
    get_chained_resume,
)
from tai42_contract.tools import get_run_delivery_id
from tai42_kit.llm.loop import LoopThread, ModelLoop, build_model_loop
from tai42_kit.llm.platform_tools import UncarriedMediaResultError
from tai42_kit.llm.runtime import validate_structured_output
from tai42_kit.llm.stream_projection import LoopEvent
from tai42_kit.llm.structured_rail import StructuredOutputRetriesSpentError
from tai42_kit.llm.tools_on_demand import ToolsOnDemandMiddleware
from tai42_kit.llm.usage import UsageFiguresMissingError
from tai42_kit.monitoring.run_trace import open_run_trace

from tai42_skeleton.operations.model_call.errors import (
    CallerAskRefusedError,
    ProviderRefusalError,
    StepBoundReachedError,
    StructuredOutputSpentError,
    UnsupportedToolResultError,
    UsageMissingError,
)
from tai42_skeleton.operations.model_call.pause.drive import pause_drive, pending_pause
from tai42_skeleton.operations.model_call.pause.errors import PausedCheckpointMissingError
from tai42_skeleton.operations.model_call.pause.middleware import PauseMiddleware, left_pause_ends
from tai42_skeleton.operations.model_call.pause.persist import PauseIdentity
from tai42_skeleton.operations.model_call.prepare import LoopParts
from tai42_skeleton.operations.model_call.thread_store import CallThread, thread_saver
from tai42_skeleton.operations.model_call.tools import CallReach
from tai42_skeleton.sessions.settings import tool_search_settings

#: Receives each event of a streamed drive, as the kit's projection names it.
EventSink = Callable[[LoopEvent], Awaitable[None]]

#: Called once the call's lines and input are written into its thread.
Written = Callable[[], None]


@dataclass(frozen=True)
class CallEnd:
    """How a drive ended: its answer, or the pause it stopped on, with the run's figures."""

    usage: dict[str, Any]
    answer: Any = None
    pause: SuspendedInteraction | None = None


def _usage(loop: ModelLoop) -> dict[str, Any]:
    total = loop.usage_total()
    return {"input_tokens": total["input_tokens"], "output_tokens": total["output_tokens"], "cost_usd": None}


def _refusal(exc: BaseException, loop: ModelLoop, max_steps: int) -> BaseException | None:
    """The refusal a drive's failure ends the call with, or ``None`` for a failure that propagates as it is."""
    if isinstance(exc, ModelCallLimitExceededError):
        return StepBoundReachedError(max_steps)
    if isinstance(exc, StructuredOutputRetriesSpentError):
        return StructuredOutputSpentError(str(exc))
    if isinstance(exc, UsageFiguresMissingError):
        return UsageMissingError(str(exc))
    if isinstance(exc, UncarriedMediaResultError):
        return UnsupportedToolResultError(str(exc))
    if isinstance(exc, CallerAskNoLanding):
        return CallerAskRefusedError(str(exc))
    if isinstance(exc, Exception) and loop.raised_by_model_request(exc):
        return ProviderRefusalError(str(exc))
    return None


def _answer(parts: LoopParts, text: str, structured: Any) -> Any:
    response_format = parts.fields.response_format
    if response_format is None:
        return text
    return to_jsonable_python(validate_structured_output(structured, response_format))


def pause_identity(parts: LoopParts, thread: CallThread) -> PauseIdentity:
    """What a pause of this drive records: the loop's fields, the thread, the chain, the door's declaration."""
    return PauseIdentity(
        provider=thread.provider,
        stored_name=thread.stored_name,
        call=parts.fields.model_dump(mode="json"),
        run_delivery_id=get_run_delivery_id(),
        chain=get_chained_resume(),
        caller_ask_landing=door_caller_ask_landing(),
        retention_bound=thread.retention_bound(),
        minted=thread.minted,
    )


async def _built_loop(parts: LoopParts, thread: CallThread | None, can_pause: bool, trace: Any) -> ModelLoop:
    fields = parts.fields
    tools_on_demand = (
        await ToolsOnDemandMiddleware.start(
            CallReach(parts.tools.entries), search_max_results=tool_search_settings().search_max_results
        )
        if parts.tools.entries
        else None
    )
    loop_thread = (
        LoopThread(await thread_saver(thread.provider), thread.stored_name, thread.checkpoint)
        if thread is not None
        else None
    )
    return await build_model_loop(
        parts.llm,
        fields.llm_provider,
        tools=parts.tools.handles,
        instructions=fields.instructions,
        max_steps=fields.max_steps,
        system_content_kwargs=fields.system_content_kwargs,
        rail=parts.rail,
        thread=loop_thread,
        middlewares=[PauseMiddleware()] if can_pause else [],
        tools_on_demand=tools_on_demand,
        trace=trace,
    )


async def _stored_answer(loop: ModelLoop, parts: LoopParts) -> CallEnd | None:
    """The answer a thread already ended on, where the resumed step stands at no pause; ``None`` where it pauses."""
    snapshot = await loop.graph.aget_state(loop.config)
    if snapshot.created_at is None:
        raise PausedCheckpointMissingError(str(loop.config.get("configurable", {}).get("thread_id")))
    if any(task.interrupts for task in snapshot.tasks or ()):
        return None
    values = snapshot.values or {}
    messages = values.get("messages") or []
    text = messages[-1].text if messages else ""
    return CallEnd(usage=_usage(loop), answer=_answer(parts, text, values.get("structured_response")))


async def _driven(
    loop: ModelLoop, parts: LoopParts, messages: Sequence[BaseMessage], resume: Any, sink: EventSink | None
) -> tuple[str, Any]:
    """Run or stream the loop to its end; its final text and structured response."""
    if sink is None:
        state = await loop.run(messages, resume=resume)
        last = state.get("messages") or []
        return (last[-1].text if last else ""), state.get("structured_response")
    text, structured = "", None
    async for event in loop.stream(messages, resume=resume):
        if event.name == "message.final":
            text, structured = event.data["text"], event.data.get("structured")
        await sink(event)
    return text, structured


async def _left_ends(loop: ModelLoop) -> list[ToolMessage]:
    """The ends of the pauses left at the point of the thread the call goes on from."""
    snapshot = await loop.graph.aget_state(loop.config)
    return left_pause_ends(snapshot.values.get("messages", []))


async def drive_call(
    parts: LoopParts,
    thread: CallThread | None,
    *,
    can_pause: bool,
    messages: Sequence[BaseMessage] = (),
    resume: Any = None,
    sink: EventSink | None = None,
    written: Written | None = None,
) -> CallEnd:
    """Drive the loop once: with ``messages`` written into the thread first, or ``resume`` answering its pause.

    The write of ``messages`` ends each pause left in the thread.
    """
    with open_run_trace(input_=None) as root:
        loop = await _built_loop(parts, thread, can_pause, root.context)
        try:
            async with pause_drive(can_pause, parts.tools.questions) as pause:
                if resume is not None and (stored := await _stored_answer(loop, parts)) is not None:
                    return stored
                if thread is not None and messages:
                    await loop.write([*await _left_ends(loop), *messages])
                    if written is not None:
                        written()
                    messages = ()
                text, structured = await _driven(loop, parts, messages, resume, sink)
                usage = _usage(loop)
                if can_pause and thread is not None:
                    identity = pause_identity(parts, thread)
                    paused = await pending_pause(loop.graph, loop.config, identity, pause)
                    if paused is not None:
                        return CallEnd(usage=usage, pause=paused)
                answer = _answer(parts, text, structured)
        except BaseException as exc:
            refusal = _refusal(exc, loop, parts.fields.max_steps)
            if refusal is None:
                raise
            raise refusal from exc
        root.record_output(answer)
        return CallEnd(usage=usage, answer=answer)


__all__ = ["CallEnd", "EventSink", "Written", "drive_call", "pause_identity"]
