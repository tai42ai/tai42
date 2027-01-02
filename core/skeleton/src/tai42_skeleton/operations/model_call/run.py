"""One drive of a model call's loop: its first run or its resume, to an answer, a pause or a refusal.

The loop is the kit's, with the pause's hook first where the run can pause. A drive that ends on the call's stop tools
has the answer ``None``: no model spoke after them. A drive that ends with neither an answer, nor on a stop tool, nor a
pause ends with the refusal its cause maps to; a cause no refusal names propagates as it is. Whoever ends the
run takes down what such a drive left. An input whose own request the provider refused is taken back out of the thread.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.messages import BaseMessage, ToolMessage
from pydantic_core import to_jsonable_python
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    CallerAskNoLanding,
    SuspendedInteraction,
)
from tai42_contract.retry import FailureState, note_failure_state, raised_state
from tai42_contract.tools import get_run_delivery_id
from tai42_kit.interactions.park_index import DriveLease
from tai42_kit.llm.loop import LoopThread, ModelLoop, build_model_loop
from tai42_kit.llm.model_requests import CutOffToolCallError
from tai42_kit.llm.platform_tools import UncarriedMediaResultError
from tai42_kit.llm.runtime import validate_structured_output
from tai42_kit.llm.stream_projection import LoopEvent
from tai42_kit.llm.structured_rail import CutOffStructuredAnswerError, StructuredOutputRetriesSpentError
from tai42_kit.llm.usage import UsageFiguresMissingError
from tai42_kit.monitoring.run_trace import open_run_trace
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.operations.model_call.content import InputMessages
from tai42_skeleton.operations.model_call.errors import (
    CallerAskRefusedError,
    ProviderRefusalError,
    StepBoundReachedError,
    StructuredOutputCutOffError,
    StructuredOutputSpentError,
    ToolCallCutOffError,
    UnsupportedToolResultError,
    UsageMissingError,
)
from tai42_skeleton.operations.model_call.pause.drive import DrivePause, pause_bindings, pending_pause
from tai42_skeleton.operations.model_call.pause.errors import PausedCheckpointMissingError
from tai42_skeleton.operations.model_call.pause.middleware import PauseMiddleware, left_pause_ends
from tai42_skeleton.operations.model_call.pause.persist import PauseIdentity
from tai42_skeleton.operations.model_call.pause.takedown import ThreadLeft, end_left, thread_left
from tai42_skeleton.operations.model_call.prepare import LoopParts
from tai42_skeleton.operations.model_call.thread_store import CallThread, thread_saver
from tai42_skeleton.presets.secret_refs import take_out_secrets

#: Receives each event of a streamed drive, as the kit's projection names it.
EventSink = Callable[[LoopEvent], Awaitable[None]]

#: Called once the call's lines and input are written into its thread.
Written = Callable[[], None]


@dataclass(frozen=True)
class CallEnd:
    """How a drive ended: its answer, ``None`` after a stop tool, or the pause it stopped on, with the run's figures."""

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
    if isinstance(exc, CutOffStructuredAnswerError):
        return StructuredOutputCutOffError(str(exc))
    if isinstance(exc, CutOffToolCallError):
        return ToolCallCutOffError(str(exc))
    if isinstance(exc, UsageFiguresMissingError):
        return UsageMissingError(str(exc))
    if isinstance(exc, UncarriedMediaResultError):
        return UnsupportedToolResultError(str(exc))
    if isinstance(exc, CallerAskNoLanding):
        return CallerAskRefusedError(str(exc))
    if isinstance(exc, Exception) and loop.model_request_error(exc) is not None:
        return ProviderRefusalError(error_text(exc))
    return None


def _answer(parts: LoopParts, text: str | None, structured: Any) -> Any:
    response_format = parts.fields.response_format
    if response_format is None:
        return text
    return to_jsonable_python(validate_structured_output(structured, response_format))


def pause_identity(
    parts: LoopParts, thread: CallThread, dispatched_under: str | None, requests_made: int
) -> PauseIdentity:
    """What a pause of this drive records: the loop's fields, the thread, the chain key and the run's end record.

    The fields name the provider the model was built for, so the resumed loop goes on with it.
    A secret of the fields is recorded as the reference it was read by; one that names none raises ``ValueError``.
    """
    call, secrets = take_out_secrets({**parts.fields.model_dump(), "llm_provider": parts.provider})
    return PauseIdentity(
        provider=thread.provider,
        stored_name=thread.stored_name,
        call=to_jsonable_python(call),
        secrets=secrets,
        requests_made=requests_made,
        run_delivery_id=get_run_delivery_id(),
        end_record=tai42_app.interactions.capture_run_end_record(),
        dispatched_under=dispatched_under,
        retention_bound=thread.retention_bound(),
        minted=thread.minted,
    )


async def _built_loop(
    parts: LoopParts, thread: CallThread | None, can_pause: bool, trace: Any, requests_made: int
) -> ModelLoop:
    fields = parts.fields
    loop_thread = (
        LoopThread(await thread_saver(thread.provider, thread.retention), thread.stored_name, thread.checkpoint)
        if thread is not None
        else None
    )
    return await build_model_loop(
        parts.llm,
        parts.provider,
        tools=parts.tools.handles,
        instructions=fields.instructions,
        max_steps=fields.max_steps,
        system_content_kwargs=fields.system_content_kwargs,
        rail=parts.rail,
        thread=loop_thread,
        middlewares=[PauseMiddleware()] if can_pause else [],
        trace=trace,
        requests_made=requests_made,
        context_overflow=parts.context_overflow,
        summary_llm=parts.summary_llm,
        stop_after=fields.stop_after_tools,
    )


async def _begin_resumed(loop: ModelLoop, lease: DriveLease) -> None:
    """Mark the step ``lease`` holds as begun, unless its thread's run has ended: such a resume runs no step.

    A thread that holds no checkpoint raises: run, the graph would start another run of it.
    """
    held = await loop.graph.aget_state(loop.config)
    if held.created_at is None:
        raise PausedCheckpointMissingError(str(loop.config.get("configurable", {}).get("thread_id")))
    if held.tasks:
        await lease.begin()


async def _driven(
    loop: ModelLoop, messages: Sequence[BaseMessage], resume: Any, sink: EventSink | None
) -> tuple[str | None, Any]:
    """Run or stream the loop to its end; its final text, ``None`` where tools ended it, and structured response."""
    if sink is None:
        state = await loop.run(messages, resume=resume)
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        text = None if last is None or isinstance(last, ToolMessage) else last.text
        return text, state.get("structured_response")
    text, structured = None, None
    async for event in loop.stream(messages, resume=resume):
        if event.name == "message.final":
            text, structured = event.data["text"], event.data.get("structured")
        await sink(event)
    return text, structured


async def drive_call(
    parts: LoopParts,
    thread: CallThread | None,
    *,
    can_pause: bool,
    pause: DrivePause,
    dispatched_under: str | None,
    messages: InputMessages | None = None,
    resume: Any = None,
    requests_made: int = 0,
    sink: EventSink | None = None,
    written: Written | None = None,
) -> CallEnd:
    """Drive the loop once: with ``messages`` written into the thread first, or ``resume`` answering its pause.

    The write of ``messages`` ends each pause left in the thread; what those pauses marked is then taken down by the
    takedown's rule, inside the thread's hold: no live step of the thread can stand there, since the hold is given only
    once none stands and a step is persisted only by a drive holding the thread. A resume of a thread whose run has
    ended asks the model nothing and ends with the answer the thread holds; any other resume marks its step as begun
    first, and one whose step was begun runs nothing and raises ``DriveBegunError``. ``dispatched_under`` is the chain
    key the call was dispatched under, kept with its pause. ``pause`` is the caller's, and holds what the drive came to
    of its pause; a drive that raises takes nothing down, its caller does where the raise ends the run. A drive that
    ends with an answer withdraws the questions its calls stored. ``requests_made`` are the model requests the call's
    earlier drives made, counted against its step bound.

    Where the provider refuses what the first request holds, the call's input is taken back out of the thread, the
    lines written with it left in words; after any other failure the thread stands as it is.
    """
    with open_run_trace(input_=None) as root:
        loop = await _built_loop(parts, thread, can_pause, root.context, requests_made)
        unwritten: Sequence[BaseMessage] = messages.written if messages is not None else ()
        try:
            async with pause_bindings(can_pause, pause):
                if pause.resumed is not None:
                    await _begin_resumed(loop, pause.resumed[0])
                if thread is not None and unwritten:
                    left = await thread_left(thread.key)
                    await loop.write([*left_pause_ends(await loop.history()), *unwritten])
                    if written is not None:
                        written()
                    unwritten = ()
                    await end_left((), DrivePause(), left)
                text, structured = await _driven(loop, unwritten, resume, sink)
                usage = _usage(loop)
                if can_pause and thread is not None:
                    paused = await pending_pause(
                        loop.graph,
                        loop.config,
                        partial(pause_identity, parts, thread, dispatched_under, loop.requests_made),
                        pause,
                    )
                    if paused is not None:
                        return CallEnd(usage=usage, pause=paused)
                answer = _answer(parts, text, structured)
                await end_left(parts.tools.questions, DrivePause(), ThreadLeft())
        except BaseException as exc:
            if thread is not None and messages is not None and loop.first_request_refused:
                await loop.write(messages.taken_back)
            request_error = loop.model_request_error(exc)
            if request_error is not None and raised_state(request_error) is FailureState.NOT_KNOWN:
                # The refusal it leaves as says that the provider answered.
                note_failure_state(FailureState.NOT_KNOWN)
            refusal = _refusal(exc, loop, parts.fields.max_steps)
            if refusal is None:
                raise
            raise refusal from exc
        root.record_output(answer)
        return CallEnd(usage=usage, answer=answer)


__all__ = ["CallEnd", "EventSink", "Written", "drive_call", "pause_identity"]
