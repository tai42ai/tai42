"""``POST /api/model-call``: the model call's own door, answering in JSON or as a stream of the run's events.

The body is the model call's arguments and the ``subject`` a pause is indexed under; an unknown key is refused. The
call dispatches the ``model_call`` tool under the door, as every tool door dispatches. ``Accept: text/event-stream``
streams the run's events once the call has passed its refusals and its wait on a busy thread, a running call's or a
paused run's, each frame ``event: <name>`` and ``data: <json>``, and ends on one ``result`` or ``error`` frame; a
client that leaves the stream ends the run. The JSON form answers once the run has ended or paused.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastmcp.exceptions import ToolError
from pydantic_core import to_jsonable_python
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from tai42_contract.app import tai42_app
from tai42_contract.app.facets.routing import DeclaredRouteMetadata
from tai42_contract.errors import OperationError
from tai42_contract.interactions import VisitOutcome
from tai42_kit.llm.stream_projection import LoopEvent

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.operations.adapter import attach_operation_route, parse_json_object
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import OperationFailedError
from tai42_skeleton.operations.model_call.arguments import read_arguments
from tai42_skeleton.operations.model_call.errors import BudgetSpentError, ModelCallEndError
from tai42_skeleton.operations.model_call.input import ModelCallRequest
from tai42_skeleton.operations.model_call.names import MODEL_CALL_TOOL
from tai42_skeleton.operations.model_call.operation import API_MODEL_CALL_DOOR, CallReport, model_call, reporting_call
from tai42_skeleton.operations.response_models.model_call import ModelCallAnswer
from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.states import api_context

_PATH = "/api/model-call"
_METHOD = "POST"
_STREAM = "text/event-stream"
_STREAM_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}
_LEAVE_READ_SECONDS = 1.0


def _ended_by(exc: BaseException) -> OperationError:
    """The typed error a dispatch's failure answers with."""
    if isinstance(exc, OperationError):
        return exc
    if isinstance(exc, ToolError) and isinstance(exc.__cause__, OperationError):
        return exc.__cause__
    if isinstance(exc, TurnTimeoutError):
        return BudgetSpentError(error_text(exc))
    return OperationFailedError(f"the model call failed: {error_text(exc)}")


async def _dispatch(request: ModelCallRequest, report: CallReport) -> VisitOutcome:
    arguments = request.model_dump(mode="json", exclude={"subject"}, exclude_unset=True)
    with (
        api_context.live_door_scope(api_context.entered_door(), request.subject, attribute=True),
        reporting_call(report),
    ):
        try:
            return await tai42_app.interactions.visit(
                target_name=MODEL_CALL_TOOL,
                cancel=[],
                resume=[],
                start=lambda extras: tai42_app.tools.run_tool(
                    MODEL_CALL_TOOL, arguments, offload_sync=True, extras=extras
                ),
                extras={},
                receives_outcome=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise _ended_by(exc) from exc


def _answer(outcome: VisitOutcome, report: CallReport) -> dict[str, Any]:
    """The JSON form's object: the run's row, its answer or its pause, and its figures."""
    if report.end is None:
        raise OperationFailedError("the model call ended without reporting its end")
    body: dict[str, Any] = {"run_id": report.run_id, "usage": report.end.usage}
    if report.end.pause is not None:
        body["pause"] = tai42_app.interactions.run_answer(outcome).model_dump(mode="json")
    else:
        body["answer"] = report.end.answer
    return to_jsonable_python(body)


def _frame(name: str, data: Any) -> bytes:
    return f"event: {name}\ndata: {json.dumps(to_jsonable_python(data), ensure_ascii=False)}\n\n".encode()


def _error_frame(exc: OperationError) -> bytes:
    code = type(exc).code if isinstance(exc, ModelCallEndError) else "engine_error"
    return _frame("error", {"code": code, "message": exc.message})


def _closing_frames(producer: asyncio.Task[VisitOutcome], report: CallReport) -> list[bytes]:
    """The frames that end a stream: ``usage`` and ``result``, or one ``error``."""
    failure = producer.exception()
    if failure is not None:
        return [_error_frame(_ended_by(failure))]
    try:
        answer = _answer(producer.result(), report)
    except OperationError as exc:
        return [_error_frame(exc)]
    return [_frame("usage", answer["usage"]), _frame("result", answer)]


async def _streamed(request: Request, call: ModelCallRequest) -> Response:
    """The run's events as a stream, once the call has passed its refusals; a refusal is its status, no frame."""
    frames: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def sink(event: LoopEvent) -> None:
        await frames.put(_frame(event.name, event.data))

    report = CallReport(sink=sink)
    producer = asyncio.create_task(_dispatch(call, report))
    ready = asyncio.create_task(report.ready.wait())
    await asyncio.wait({producer, ready}, return_when=asyncio.FIRST_COMPLETED)
    if not report.ready.is_set():
        ready.cancel()
        raise _ended_by(producer.exception() or OperationFailedError("the model call ended before it ran"))
    producer.add_done_callback(lambda _done: frames.put_nowait(None))

    async def stream() -> AsyncIterator[bytes]:
        try:
            while (frame := await frames.get()) is not None:
                yield frame
            if not producer.cancelled():
                for frame in _closing_frames(producer, report):
                    yield frame
        finally:
            producer.cancel()

    async def leave_ends_run() -> None:
        while not producer.done():
            if await request.is_disconnected():
                producer.cancel()
                return
            await asyncio.sleep(_LEAVE_READ_SECONDS)

    watcher = asyncio.create_task(leave_ends_run())
    producer.add_done_callback(lambda _done: watcher.cancel())
    return StreamingResponse(stream(), media_type=_STREAM, headers=_STREAM_HEADERS)


@http_surface().custom_route(
    _PATH,
    name=operation_metadata_of(model_call).name,
    door=API_MODEL_CALL_DOOR.name,
    methods=[_METHOD],
    summary="Call a model",
    tags=["model-call"],
    request_model=ModelCallRequest,
    response_model=ModelCallAnswer,
    success_media_types={"POST": ("application/json", _STREAM)},
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 403, 404, 409, 422, 500, 501, 502, 503, 504),
        success_status=200,
    ),
    action="write",
)
async def call_model(request: Request) -> Response:
    """Call a model; the answer in JSON, or the run's events as a stream where the caller accepts one."""
    try:
        call = read_arguments(ModelCallRequest, parse_json_object(await request.body()))
        if _STREAM in request.headers.get("accept", ""):
            return await _streamed(request, call)
        report = CallReport()
        outcome = await _dispatch(call, report)
        return JSONResponse({"data": _answer(outcome, report)})
    except OperationError as exc:
        return JSONResponse({"error": exc.message, **exc.extra}, status_code=exc.status)


attach_operation_route(operation_metadata_of(model_call), path=_PATH, method=_METHOD)

__all__ = ["call_model"]
