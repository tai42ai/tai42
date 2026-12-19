"""``POST /api/model-call``: its JSON answer, its stream of the run's events and how a leaving client ends the run."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import Any, Literal

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_kit.llm.stream_projection import LoopEvent

import tai42_skeleton.routers.model_call as router
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.errors import StepBoundReachedError, UsageMissingError
from tai42_skeleton.operations.model_call.operation import CallReport
from tai42_skeleton.operations.model_call.run import CallEnd

from .._http_requests import http_request
from ._sse_stream import stream_chunks

_USAGE = {"input_tokens": 3, "output_tokens": 2, "cost_usd": None}


def _call(body: Any, *, stream: bool = False, after_body: Literal["body", "disconnect"] = "body") -> Request:
    headers = {"content-type": "application/json", **({"accept": "text/event-stream"} if stream else {})}
    return http_request(
        "POST", "/api/model-call", body=json.dumps(body).encode(), headers=headers, after_body=after_body
    )


def _body(response: Response) -> Any:
    return json.loads(bytes(response.body))


def _frames(chunks: list[str]) -> list[tuple[str, Any]]:
    out = []
    for chunk in chunks:
        name, data = chunk.strip().split("\n", 1)
        out.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return out


class _Dispatch:
    """The tool dispatch the route makes, standing in for the model call it would run."""

    def __init__(
        self,
        *,
        events: Sequence[LoopEvent] = (),
        end: CallEnd | None = None,
        raises: Exception | None = None,
        before_ready: bool = False,
        hold: asyncio.Event | None = None,
    ) -> None:
        self.events, self.end, self.raises, self.before_ready, self.hold = list(events), end, raises, before_ready, hold
        self.cancelled = False
        self.arguments: dict[str, Any] | None = None

    async def __call__(self, request: Any, report: CallReport) -> Any:
        self.arguments = request.model_dump(mode="json", exclude={"subject"}, exclude_unset=True)
        if self.raises is not None and self.before_ready:
            raise self.raises
        report.run_id = "run-1"
        report.ready.set()
        for event in self.events:
            assert report.sink is not None
            await report.sink(event)
        try:
            if self.hold is not None:
                await self.hold.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.raises is not None:
            raise self.raises
        report.end = self.end
        return None


@pytest.fixture
def dispatch(monkeypatch: pytest.MonkeyPatch) -> _Dispatch:
    holder = _Dispatch(end=CallEnd(usage=_USAGE, answer="hello", pause=None))

    async def _run(request: Any, report: CallReport) -> Any:
        return await holder(request, report)

    monkeypatch.setattr(router, "_dispatch", _run)
    return holder


async def test_the_json_form_answers_the_run_its_answer_and_its_figures(dispatch: _Dispatch) -> None:
    response = await router.call_model(_call({"input": {"text": "hi"}}))
    assert isinstance(response, JSONResponse)
    assert _body(response) == {"data": {"run_id": "run-1", "usage": _USAGE, "answer": "hello"}}


async def test_an_unknown_field_is_refused_by_name(dispatch: _Dispatch) -> None:
    response = await router.call_model(_call({"input": {"text": "hi"}, "colour": "blue"}))
    assert response.status_code == 400
    assert _body(response) == {"error": "unknown field colour"}
    assert dispatch.arguments is None


async def test_the_stream_carries_the_events_then_usage_and_result(dispatch: _Dispatch) -> None:
    dispatch.events = [
        LoopEvent(name="message.delta", data={"text": "hel"}, message_id="m1"),
        LoopEvent(name="message.final", data={"text": "hello"}, message_id="m1"),
    ]
    response = await router.call_model(_call({"input": {"text": "hi"}}, stream=True))
    assert response.media_type == "text/event-stream"
    frames = _frames(await stream_chunks(response))
    assert [name for name, _ in frames] == ["message.delta", "message.final", "usage", "result"]
    assert frames[-2][1] == _USAGE
    assert frames[-1][1] == {"run_id": "run-1", "usage": _USAGE, "answer": "hello"}


@pytest.mark.parametrize(
    ("error", "code"), [(StepBoundReachedError(3), "step_bound"), (UsageMissingError("no usage"), "usage_missing")]
)
async def test_an_end_without_an_answer_is_the_streams_error_frame(
    dispatch: _Dispatch, error: Exception, code: str
) -> None:
    dispatch.raises = error
    frames = _frames(await stream_chunks(await router.call_model(_call({"input": {"text": "hi"}}, stream=True))))
    assert frames[-1][0] == "error"
    assert frames[-1][1]["code"] == code


async def test_a_refusal_before_the_run_is_a_status_and_no_frame(dispatch: _Dispatch) -> None:
    dispatch.raises, dispatch.before_ready = BadRequestError("empty input"), True
    response = await router.call_model(_call({"input": {}}, stream=True))
    assert response.status_code == 400
    assert _body(response) == {"error": "empty input"}


async def test_a_client_leaving_the_stream_ends_the_run(dispatch: _Dispatch, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router, "_LEAVE_READ_SECONDS", 0.01)
    dispatch.hold = asyncio.Event()
    response = await router.call_model(_call({"input": {"text": "hi"}}, stream=True, after_body="disconnect"))
    for _ in range(100):
        if dispatch.cancelled:
            break
        await asyncio.sleep(0.01)
    assert dispatch.cancelled
    await response.body_iterator.aclose()  # type: ignore[attr-defined]


async def test_a_client_leaving_the_json_form_ends_nothing(dispatch: _Dispatch) -> None:
    response = await router.call_model(_call({"input": {"text": "hi"}}, after_body="disconnect"))
    assert _body(response)["data"]["answer"] == "hello"
    assert not dispatch.cancelled
