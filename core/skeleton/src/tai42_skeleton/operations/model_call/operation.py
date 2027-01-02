"""The model-call operation: its tool face ``model_call``, its door ``api:model-call`` and the report its route reads.

The operation checks its arguments, waits until no other drive and no paused run is left on its thread, writes the
lines handed and its input into the thread, and drives the loop to an answer or a pause. Its route deposits a report
the outermost model call fills: the row's id, how the drive ended, and, for a stream, the sink each event goes to; a
model call nested under it sees none.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from pydantic import PositiveInt
from tai42_contract.conversations import current_hand_over_receipt, reset_hand_over_receipt, set_hand_over_receipt
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import UnavailableError
from tai42_contract.interactions import get_chained_resume
from tai42_contract.presets import PresetSpec
from tai42_contract.retry import RetryLevel, ToolRetry
from tai42_contract.template import TemplatedText
from tai42_kit.utils.state_context import current_state_context

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    UpstreamError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.model_call.arguments import read_arguments
from tai42_skeleton.operations.model_call.composed_tools import composed_tools
from tai42_skeleton.operations.model_call.content import bind_uploads
from tai42_skeleton.operations.model_call.input import (
    ModelCallArguments,
    ModelCallInputBody,
    NonBlank,
    OwnContextOverflow,
    OwnThreadRetention,
    StopAfterToolNames,
    StructuredOutputRetries,
    ToolsReach,
)
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RUN_KIND
from tai42_skeleton.operations.model_call.pause.drive import DrivePause
from tai42_skeleton.operations.model_call.pause.takedown import ThreadLeft, end_left
from tai42_skeleton.operations.model_call.pause.thread_wait import thread_held_for_call
from tai42_skeleton.operations.model_call.prepare import PreparedCall, prepare_call
from tai42_skeleton.operations.model_call.run import CallEnd, EventSink, drive_call
from tai42_skeleton.operations.model_call.thread_store import (
    mark_minted_thread_finished,
    mark_thread_active,
    refuse_foreign_checkpoint,
)

API_MODEL_CALL_DOOR = DoorDeclaration(
    name="api:model-call",
    identity="caller",
    thread="one-shot",
    may_start=(MODEL_CALL_RUN_KIND,),
    owner=__name__,
)


@dataclass
class CallReport:
    """What the outermost model call under a route reports to it: its row, its end and its readiness to run."""

    sink: EventSink | None = None
    run_id: str | None = None
    end: CallEnd | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)


_report: ContextVar[CallReport | None] = ContextVar("tai42_model_call_report", default=None)


@contextmanager
def reporting_call(report: CallReport) -> Iterator[CallReport]:
    """Deposit ``report`` for the model call the wrapped dispatch runs."""
    token = _report.set(report)
    try:
        yield report
    finally:
        _report.reset(token)


@contextmanager
def _taken_for_this_call() -> Iterator[tuple[CallReport | None, Any]]:
    """Take the route's report and the turn's hand-over receipt for this call; a call nested in it sees neither."""
    report, receipt = _report.get(), current_hand_over_receipt()
    report_token, receipt_token = _report.set(None), set_hand_over_receipt(None)
    try:
        yield report, receipt
    finally:
        reset_hand_over_receipt(receipt_token)
        _report.reset(report_token)


async def _driven(prepared: PreparedCall, pause: DrivePause, report: CallReport | None, receipt: Any) -> CallEnd:
    """Drive a call that holds its thread, its uploads bound and its route told it runs.

    The thread may have been deleted while the call waited for it, so its checkpoint is looked up again.
    """
    thread = prepared.thread
    if thread is not None and not thread.minted:
        await refuse_foreign_checkpoint(thread)
        await mark_thread_active(thread)
    await bind_uploads(prepared.input)
    if report is not None:
        context = current_state_context()
        report.run_id = context.run if context is not None else None
        report.ready.set()
    pause_stands = False
    routing = get_chained_resume()
    try:
        if thread is not None and thread.minted and thread.retention is not None:
            # Inside the try: the mark records the thread's own waiting, which only its finish lets go of.
            await mark_thread_active(thread)
        end = await drive_call(
            prepared.parts,
            thread,
            can_pause=prepared.can_pause,
            pause=pause,
            dispatched_under=None if routing is None else routing.chain_key,
            messages=prepared.input.messages,
            sink=report.sink if report is not None else None,
            written=receipt.mark if receipt is not None else None,
        )
        pause_stands = end.pause is not None
    finally:
        if thread is not None and thread.minted and not pause_stands:
            await mark_minted_thread_finished(thread.provider, thread.stored_name, thread.retention)
    return end


async def run_model_call(arguments: ModelCallArguments) -> Any:
    """Run one model call: its answer, ``None`` after a stop tool, or the platform's sentinel where it paused.

    A first call is never redelivered, so every raise ends its run and takes down what its drive left, once the thread
    is let go: a takedown holds the thread itself.
    """
    with _taken_for_this_call() as (report, receipt):
        prepared = await prepare_call(arguments)
        pause = DrivePause()
        try:
            async with thread_held_for_call(prepared.thread):
                end = await _driven(prepared, pause, report, receipt)
        except BaseException:
            await asyncio.shield(end_left(prepared.parts.tools.questions, pause, ThreadLeft()))
            raise
        if report is not None:
            report.end = end
        return end.pause if end.pause is not None else end.answer


@operation(
    summary="Call a model",
    tags=["model-call"],
    errors=[
        BadRequestError,
        ConflictError,
        NotFoundError,
        NotSupportedError,
        OperationFailedError,
        UnavailableError,
        UpstreamError,
        ValidationRejectedError,
    ],
    run_kind=MODEL_CALL_RUN_KIND,
    pauses=True,
    tool_refs=composed_tools,
)
async def model_call(
    input: ModelCallInputBody | None = None,  # noqa: A002 - the field's name in the model call's input
    instructions: TemplatedText | None = None,
    tools: ToolsReach | None = None,
    presets: list[PresetSpec] | None = None,
    retry: ToolRetry = RetryLevel.NEVER_REACHED,
    stop_after_tools: StopAfterToolNames = None,
    response_format: TemplatedText | dict[str, Any] | None = None,
    structured_output_retries: StructuredOutputRetries = None,
    llm_provider: str | None = None,
    llm_kwargs: dict[str, Any] | None = None,
    max_steps: PositiveInt | None = None,
    context_overflow: OwnContextOverflow = None,
    thread: NonBlank | None = None,
    checkpoint: NonBlank | None = None,
    checkpoint_provider: NonBlank | None = None,
    thread_retention: OwnThreadRetention = None,
    system_content_kwargs: dict[str, Any] | None = None,
    user_content_kwargs: dict[str, Any] | None = None,
) -> Any:
    """Call a model with a prompt, optional tools, an optional answer schema and an optional thread it remembers; returns the answer."""  # noqa: E501 - the description a model reads is one line, and a break would be part of it
    given = {
        "input": input,
        "instructions": instructions,
        "tools": tools,
        "presets": presets,
        "retry": retry,
        "stop_after_tools": stop_after_tools,
        "response_format": response_format,
        "structured_output_retries": structured_output_retries,
        "llm_provider": llm_provider,
        "llm_kwargs": llm_kwargs,
        "max_steps": max_steps,
        "context_overflow": context_overflow,
        "thread": thread,
        "checkpoint": checkpoint,
        "checkpoint_provider": checkpoint_provider,
        "thread_retention": thread_retention,
        "system_content_kwargs": system_content_kwargs,
        "user_content_kwargs": user_content_kwargs,
    }
    return await run_model_call(read_arguments(ModelCallArguments, given))


__all__ = ["API_MODEL_CALL_DOOR", "CallReport", "model_call", "reporting_call", "run_model_call"]
