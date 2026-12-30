"""``POST /api/model-call``: its JSON answer, its stream of the run's events and how a leaving client ends the run.

The leaving client's cases run the model call on the platform's own app, its run row on a recording runs index: one
that leaves inside a tool call ends the run ``aborted`` with no model request after it; one that leaves once the run
paused, before its ``result`` frame, leaves it ``parked``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.interactions import SuspendedInteraction, get_resume_continuation_tool
from tai42_contract.states import StateContext
from tai42_kit.llm.stream_projection import LoopEvent
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until
from tai42_kit.utils.state_context import state_context

import tai42_skeleton.routers.model_call as router
from tai42_skeleton.interactions import visit
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.errors import StepBoundReachedError, UsageMissingError
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.operation import CallReport
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.run import CallEnd

from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.scripted_chat import answer, call
from .._http_requests import http_request
from ..operations.model_call._rig import DURABLE, RigStores, bind_rig_stores, on_the_platform
from ._sse_stream import stream_chunks

_USAGE = {"input_tokens": 3, "output_tokens": 2, "cost_usd": None}


def _call(
    body: Any, *, stream: bool = False, after_body: Literal["body", "disconnect", "connected"] = "body"
) -> Request:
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
                await park_until(self.hold)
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


async def test_a_run_that_ended_on_a_stop_tool_answers_null_in_both_forms(dispatch: _Dispatch) -> None:
    dispatch.end = CallEnd(usage=_USAGE)
    ended = {"run_id": "run-1", "usage": _USAGE, "answer": None}
    assert _body(await router.call_model(_call({"input": {"text": "hi"}}))) == {"data": ended}
    frames = _frames(await stream_chunks(await router.call_model(_call({"input": {"text": "hi"}}, stream=True))))
    assert frames == [("usage", _USAGE), ("result", ended)]


async def test_an_unknown_field_is_refused_by_name(dispatch: _Dispatch) -> None:
    response = await router.call_model(_call({"input": {"text": "hi"}, "colour": "blue"}))
    assert response.status_code == 400
    assert _body(response) == {"error": "unknown field colour"}
    assert dispatch.arguments is None


async def test_an_unknown_field_inside_the_body_is_refused_by_its_place(dispatch: _Dispatch) -> None:
    preset = {"name": "p", "base_tool": "send", "fixed_kwarg": {"to": "me"}}
    response = await router.call_model(_call({"input": {"text": "hi"}, "presets": [preset]}))
    assert response.status_code == 400
    assert _body(response) == {"error": "unknown field presets.0.fixed_kwarg"}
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
    await poll_until(lambda: dispatch.cancelled)
    await response.body_iterator.aclose()  # type: ignore[attr-defined]


async def test_a_client_leaving_the_json_form_ends_nothing(dispatch: _Dispatch) -> None:
    response = await router.call_model(_call({"input": {"text": "hi"}}, after_body="disconnect"))
    assert _body(response)["data"]["answer"] == "hello"
    assert not dispatch.cancelled


def _leaving_stream(body: Any, leaving: asyncio.Event) -> Request:
    """A stream request whose client is connected until ``leaving`` is set, then gone."""
    base = _call(body, stream=True, after_body="connected")
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}
        if leaving.is_set():
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        raise AssertionError("a connected client's read returns only when it leaves")

    return Request(base.scope, receive)


@pytest.fixture
def platform_stream(
    monkeypatch: pytest.MonkeyPatch, preset_manager_restored: Any
) -> tuple[RecordingRunIndexStore, RigStores]:
    monkeypatch.setattr(router, "_LEAVE_READ_SECONDS", 0.01)
    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    return install_run_index_store(monkeypatch, RecordingRunIndexStore()), stores


_DOOR = StateContext(door="api:model-call", candidates=None, thread=None)


@pytest.mark.usefixtures("preset_use_admitted")
async def test_a_client_leaving_the_stream_inside_a_tool_call_ends_the_run_aborted(
    monkeypatch: pytest.MonkeyPatch, platform_stream: tuple[RecordingRunIndexStore, RigStores]
) -> None:
    runs, stores = platform_stream
    model = stores.script(call("hold_on"), answer("never read"))
    leaving = asyncio.Event()
    cut: list[bool] = []

    async with on_the_platform(monkeypatch) as app:

        @app.tools.tool(force=True, name="hold_on")
        async def hold_on() -> str:
            """Holds the call until it is cut."""
            leaving.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cut.append(True)
                raise
            return "never"

        with state_context(_DOOR):
            response = await router.call_model(
                _leaving_stream({"input": {"text": "hi"}, "tools": ["hold_on"]}, leaving)
            )
            await poll_until(lambda: bool(runs.terminals))
            await response.body_iterator.aclose()  # type: ignore[attr-defined]

    assert runs.outcomes == ["aborted"]
    assert cut == [True]
    assert len(model.sent) == 1


@pytest.mark.usefixtures("preset_use_admitted")
async def test_a_client_leaving_the_stream_once_the_run_paused_leaves_it_parked(
    monkeypatch: pytest.MonkeyPatch, platform_stream: tuple[RecordingRunIndexStore, RigStores]
) -> None:
    runs, stores = platform_stream
    stores.script(call("ask_once"))
    leaving = asyncio.Event()
    cut: list[bool] = []

    async def left_while_the_pause_is_read(*_read: Any) -> Any:
        leaving.set()
        try:
            await park_until(asyncio.Event())
        except asyncio.CancelledError:
            cut.append(True)
            raise

    monkeypatch.setattr(visit, "_normalise", left_while_the_pause_is_read)

    async with on_the_platform(monkeypatch) as app:

        @app.tools.tool(force=True, name="ask_once", meta={"tai42/pauses": True})
        async def ask_once() -> SuspendedInteraction:
            """Asks a person and pauses."""
            owner = get_resume_continuation_tool()
            assert owner is not None
            return SuspendedInteraction(
                interaction_id="q1",
                expiry_at=datetime.now(UTC) + timedelta(hours=1),
                resume_owner=owner,
                interaction_ids=["q1"],
            )

        body = {"input": {"text": "hi"}, "tools": ["ask_once"], "thread": "t", "checkpoint_provider": DURABLE}
        with state_context(_DOOR):
            response = await router.call_model(_leaving_stream(body, leaving))
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                frames = _frames(await stream_chunks(response))

    assert cut == [True]
    assert "result" not in [name for name, _ in frames]
    assert runs.outcomes == ["parked"]
    assert await pause_index().live_steps(thread_key(DURABLE, stored_thread_name("alice", "t"))) != []
