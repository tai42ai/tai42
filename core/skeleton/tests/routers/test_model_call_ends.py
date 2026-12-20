"""A model call that ends without an answer, on its route: the status and the whole text of the JSON form and the
stream's ``error`` frame, run through the platform's own app. What the call wrote before it ended stays in its
thread."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastmcp.utilities.types import Audio
from tai42_contract.states import StateContext
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import in_virtual_time
from tai42_kit.utils.state_context import state_context

import tai42_skeleton.routers.model_call as router
from tai42_skeleton.operations.model_call.names import stored_thread_name

from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.scripted_chat import call
from .._http_requests import http_request
from ..operations.model_call._rig import DURABLE, RigStores, bind_rig_stores, on_the_platform
from ._sse_stream import stream_chunks

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "preset_manager_restored")

_DOOR = StateContext(door="api:model-call", candidates=None, thread=None)


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> RigStores:
    bound = RigStores()
    bind_rig_stores(monkeypatch, bound)
    return bound


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> RecordingRunIndexStore:
    return install_run_index_store(monkeypatch, RecordingRunIndexStore())


@pytest.fixture
def short_turns(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A turn budget of a fifth of a second."""
    monkeypatch.setenv("TAI_TURN_TIMEOUT_SECONDS", "0.2")
    reset_all_settings()
    yield
    monkeypatch.undo()
    reset_all_settings()


async def _ended(tool: str, *, stream: bool) -> tuple[int, Any]:
    """The status and the error of a call on thread ``t`` whose model calls ``tool``; a stream's last frame's data."""
    body = {"input": {"text": "go"}, "tools": [tool], "thread": "t", "checkpoint_provider": DURABLE}
    headers = {"content-type": "application/json", **({"accept": "text/event-stream"} if stream else {})}
    request = http_request(
        "POST", "/api/model-call", body=json.dumps(body).encode(), headers=headers, after_body="connected"
    )
    with state_context(_DOOR):
        response = await router.call_model(request)
        if not stream:
            return response.status_code, json.loads(bytes(response.body))["error"]
        name, data = (await stream_chunks(response))[-1].strip().split("\n", 1)
    assert name == "event: error"
    return response.status_code, json.loads(data.removeprefix("data: "))


def _thread_lines(stores: RigStores) -> list[str]:
    """The type of each message thread ``t`` holds, in order."""
    latest = stores.savers[DURABLE].get_tuple({"configurable": {"thread_id": stored_thread_name("alice", "t")}})
    assert latest is not None
    return [message.type for message in latest.checkpoint["channel_values"]["messages"]]


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
async def test_a_tool_that_answers_audio_ends_the_call_with_its_name(
    monkeypatch: pytest.MonkeyPatch, stores: RigStores, runs: RecordingRunIndexStore, stream: bool
) -> None:
    model = stores.script(call("speak"))
    async with on_the_platform(monkeypatch) as app:

        @app.tools.tool(force=True, name="speak")
        async def speak() -> Audio:
            """Answer a sound."""
            return Audio(data=b"a sound", format="wav")

        status, error = await _ended("speak", stream=stream)

    refusal = "tool speak answered audio, which the model call does not pass to the model"
    coded = {"code": "unsupported_tool_result", "message": refusal}
    assert (status, error) == ((200, coded) if stream else (422, refusal))
    assert len(model.sent) == 1
    assert _thread_lines(stores) == ["human", "ai"]
    assert [(end["outcome"], end["error"]) for end in runs.terminals] == [("error", refusal)]


@in_virtual_time
@pytest.mark.usefixtures("short_turns")
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
async def test_a_call_past_the_turns_budget_ends_with_the_budgets_text(
    monkeypatch: pytest.MonkeyPatch, stores: RigStores, runs: RecordingRunIndexStore, stream: bool
) -> None:
    stores.script(call("hold_on"))
    async with on_the_platform(monkeypatch) as app:

        @app.tools.tool(force=True, name="hold_on")
        async def hold_on() -> str:
            """Hold the call until it is cut."""
            await asyncio.Event().wait()
            return "never"

        status, error = await _ended("hold_on", stream=stream)

    spent = "turn exceeded the 0.2s turn timeout"
    assert (status, error) == ((200, {"code": "timeout", "message": spent}) if stream else (504, spent))
    assert [(end["outcome"], end["error"]) for end in runs.terminals] == [("error", spent)]
