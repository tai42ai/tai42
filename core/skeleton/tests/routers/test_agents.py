"""Agents router tests — the ``/api/agents`` list door and the
``/api/agents/{name}/runs`` SSE run door.

Handlers are driven directly (the router-test pattern): a FAKE agent implementing
the contract ``Agent`` ABC yields a scripted event sequence, and the module's
agent registry seam is monkeypatched to expose it. No concrete agent
implementation is referenced — the surface binds to the contract only.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncGenerator, Mapping
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.agent.events import (
    AsksFinal,
    InterruptFinal,
    RecursionLimitFinal,
    StructuredFinal,
    StructuredOutputUnresolvedFinal,
    SuspendedFinal,
)
from tai42_contract.interactions import ParkedEntry
from tai42_contract.tools import current_call_chain, get_run_delivery_id
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.run_bound import run_bound
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.agent import (
    AddressedMemory,
    Agent,
    MessageDelta,
    MessageFinal,
    ReasoningStep,
    RunUsage,
    ToolCallStep,
    ToolResultStep,
)
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware
from tai42_skeleton.operations import agents as agent_ops
from tai42_skeleton.routers import agents as router
from tai42_skeleton.routers import interactions as interactions_router
from tai42_skeleton.tools.adapters.lc_tool_to_func import build_signature


class _NonJsonPayload:
    """A live, non-JSON-native object of the kind a tool result carries (e.g. a
    ``ToolMessage.content``). It has no pydantic serializer, so a bare
    ``model_dump_json`` would raise — ``fallback=str`` renders it via ``str``."""

    def __init__(self, label: str) -> None:
        self.label = label

    def __str__(self) -> str:
        return f"non-json:{self.label}"


class _FakeInput(BaseModel):
    prompt: str
    count: int = 1


class _FakeAgent(MemorylessTestAgent):
    """A streaming agent that replays a scripted event sequence. It records the
    kwargs its ``astream`` received (to pin the ``from_tool_input`` mapping) and
    sets ``cancelled`` when a disconnect cancels it mid-run."""

    tool_name = "faker"
    tool_description = "A fake streaming agent."
    ToolInput = _FakeInput

    def __init__(
        self,
        events: list[Any] | None = None,
        *,
        raise_after: Exception | None = None,
        block: bool = False,
    ) -> None:
        self._events = events or []
        self._raise_after = raise_after
        self._block = block
        self.cancelled = False
        self.received_kwargs: dict[str, Any] | None = None

    async def run(self, **kwargs: Any) -> Any:
        return await self._drain(self.astream(**kwargs))

    async def astream(self, **kwargs: Any):  # type: ignore[override]
        self.received_kwargs = kwargs
        try:
            for event in self._events:
                yield event
            if self._raise_after is not None:
                raise self._raise_after
            if self._block:
                # Park until cancelled — models an agent still working when the
                # client disconnects.
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class _RenamingAgent(_FakeAgent):
    """Overrides ``from_tool_input`` to rename a field, so a raw pass-through
    would send the wrong kwargs — pins that the route maps through it."""

    @classmethod
    def from_tool_input(cls, validated: BaseModel) -> dict[str, Any]:
        data = {name: getattr(validated, name) for name in validated.model_fields_set}
        if "prompt" in data:
            data["user_message"] = data.pop("prompt")
        return data


class _ConfigInput(BaseModel):
    """Carries two option blobs whose ``scope`` holds a thread and a checkpoint id only the agent reads."""

    prompt: str = "hi"
    engine_options: dict[str, Any] = {}
    role_options: dict[str, Any] = {}


class _ConfigAgent(_FakeAgent):
    """Maps every field straight through to a run kwarg and reports the ids its option blobs carry."""

    ToolInput = _ConfigInput

    @classmethod
    def from_tool_input(cls, validated: BaseModel) -> dict[str, Any]:
        return {name: getattr(validated, name) for name in validated.model_fields_set}

    @classmethod
    def addressed_memory(cls, run_kwargs: Mapping[str, Any]) -> AddressedMemory:
        threads: set[str] = set()
        checkpoints: set[str] = set()
        for field in ("engine_options", "role_options"):
            scope = (run_kwargs.get(field) or {}).get("scope") or {}
            if "thread" in scope:
                threads.add(scope["thread"])
            if "checkpoint" in scope:
                checkpoints.add(scope["checkpoint"])
        return AddressedMemory(thread_ids=frozenset(threads), checkpoint_ids=frozenset(checkpoints))


# -- request builders --------------------------------------------------------


def _make_get_request() -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/agents",
        "headers": [],
        "query_string": b"",
        "client": ("1.2.3.4", 1),
        "path_params": {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _make_run_request(name: str, body: bytes, *, disconnect: bool = False) -> Request:
    scripted: list[dict] = [{"type": "http.request", "body": body, "more_body": False}]
    if disconnect:
        scripted.append({"type": "http.disconnect"})
    idx = {"i": 0}

    async def receive():
        i = idx["i"]
        if i < len(scripted):
            idx["i"] += 1
            return scripted[i]
        # Past the scripted messages: a disconnected client keeps reporting
        # disconnect; for a live one the read blocks, as a real server's does until
        # the client drops.
        if disconnect:
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        raise AssertionError("unreachable: the live connection never reports a message")

    scope = {
        "type": "http",
        "method": "POST",
        "path": f"/api/agents/{name}/runs",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
        "client": ("1.2.3.4", 1),
        "path_params": {"name": name},
    }
    return Request(scope, receive)


async def _collect(response: Response) -> list[str]:
    assert isinstance(response, StreamingResponse)
    out: list[str] = []
    async for chunk in response.body_iterator:
        out.append(chunk if isinstance(chunk, str) else bytes(chunk).decode())
    return out


def _data_frames(frames: list[str]) -> list[dict]:
    """Parse the JSON ``data:`` payloads (dropping keep-alive comments)."""
    out: list[dict] = []
    for frame in frames:
        if frame.startswith(":"):
            continue
        assert frame.startswith("data: "), frame
        out.append(json.loads(frame[len("data: ") :].strip()))
    return out


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    # One test derives its reference headers from the interactions stream route, which
    # answers 501 (not a StreamingResponse) when the interactions store is OFF;
    # configure it so the reference is the live streaming response.
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://localhost:6379/0")


@pytest.fixture
def one_agent(monkeypatch):
    """Register a single fake agent under ``faker`` on the router's registry
    seam and return a factory that swaps the agent's scripted behavior."""
    holder: dict[str, Agent] = {}

    def _install(agent: Agent) -> Agent:
        holder["faker"] = agent
        return agent

    # The registry seam lives in ``operations.agents``: the list ops call it
    # there, and the still-handler SSE run doors reach it through the same op
    # module — so one patch drives both surfaces.
    monkeypatch.setattr(agent_ops, "_agents_registry", lambda: dict(holder))
    return _install


# -- list route --------------------------------------------------------------


async def test_list_shape_and_schema_equals_run_tool_schema(one_agent):
    agent = one_agent(_FakeAgent())
    resp = await router.list_agents(_make_get_request())
    payload = json.loads(bytes(resp.body))
    assert payload["data"]["total"] == 1
    item = payload["data"]["items"][0]
    assert item["name"] == "faker"
    assert item["description"] == "A fake streaming agent."
    assert item["tool_name"] == "faker"
    # One schema source: the binding synthesizes the run tool from this exact
    # ``ToolInput`` model via ``build_signature`` (the same call the binding
    # makes), and the route publishes that same model's schema. Assert the
    # route's schema against the model read from the agent, and that the binding's
    # own signature derivation carries the identical field contract (names +
    # required set) — so a route that diverged from the model the binding builds
    # the tool from is caught.
    input_model = agent.ToolInput
    assert item["input_schema"] == input_model.model_json_schema()
    sig = build_signature(input_model, return_annotation=Any)
    assert set(sig.parameters) == set(item["input_schema"]["properties"])
    required_params = {name for name, p in sig.parameters.items() if p.default is p.empty}
    assert required_params == set(item["input_schema"].get("required", []))


# -- run route: event streaming ----------------------------------------------


async def test_run_streams_full_sequence_in_order_and_parses_back(one_agent):
    events = [
        ReasoningStep(text="thinking"),
        ToolCallStep(tool="search", args={"q": "x"}, call_id="c1"),
        ToolResultStep(tool="search", call_id="c1", result={"hits": 2}),
        MessageDelta(text="hel"),
        MessageDelta(text="lo"),
        RunUsage(input_tokens=3, output_tokens=1, total_tokens=4, model="m"),
        MessageFinal(text="hello"),
    ]
    one_agent(_FakeAgent(events))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))

    # Every scripted event arrives in order and parses back into its contract
    # model; a terminal stream.end settles the run.
    assert [f["type"] for f in frames] == [
        "reasoning_step",
        "tool_call_step",
        "tool_result_step",
        "message_delta",
        "message_delta",
        "run_usage",
        "message_final",
        "stream.end",
    ]
    assert ReasoningStep.model_validate(frames[0]).text == "thinking"
    assert ToolResultStep.model_validate(frames[2]).result == {"hits": 2}
    assert MessageFinal.model_validate(frames[6]).text == "hello"


async def test_run_flushes_connect_comment_before_first_event(one_agent):
    # The FIRST raw frame is a no-op SSE comment flushed at connect, BEFORE the first agent
    # event (which can lag while the agent thinks). It makes the first body byte arrive at
    # connect, so a fetch-reader client whose Fetch resolves a streamed response only on the
    # first body byte (Firefox; Chromium resolves on the headers) sees the stream connected
    # in ~0.1s instead of waiting up to a keepalive interval for the first frame. Mirrors the
    # interactions stream's connect frame.
    one_agent(_FakeAgent([MessageFinal(text="done")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    raw = await _collect(resp)
    assert raw[0] == ": connected\n\n"
    assert raw[0].startswith(":"), "the connect frame must be an ignorable SSE comment"
    # It precedes every data frame: the first real event follows the connect comment.
    assert _data_frames(raw)[0]["type"] == "message_final"


async def test_close_at_connect_frame_leaks_no_tasks(one_agent):
    # Closing the stream AT the connect-frame suspension (a client that drops the instant the
    # stream connects, before any event) must leave NO background task alive. The connect
    # frame is the FIRST suspension point and sits INSIDE the try whose finally cancels the
    # producer + monitor; a yield placed BEFORE the try would let GeneratorExit skip the
    # finally and LEAK those tasks (the live-run regression this pins). We assert on task
    # liveness, not `agent.cancelled`: a producer cancelled before its body runs never enters
    # astream, so the leak is only visible as an undone task.
    agent = _FakeAgent(block=True)  # its astream would park until cancelled
    one_agent(agent)
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    assert isinstance(resp, StreamingResponse)
    # body_iterator is typed as the broader AsyncContentStream; the stream endpoint always
    # returns the async generator, whose __anext__/aclose drive the suspension under test.
    gen = resp.body_iterator
    assert isinstance(gen, AsyncGenerator)
    before = asyncio.all_tasks()
    assert await gen.__anext__() == ": connected\n\n"  # suspended at the connect-frame yield
    spawned = asyncio.all_tasks() - before  # the producer + monitor the stream started
    assert spawned, "the stream should have spawned its producer/monitor tasks"
    await gen.aclose()  # GeneratorExit at that yield -> the finally must cancel + await them
    leaked = [task for task in spawned if not task.done()]
    assert leaked == [], f"closing at the connect frame leaked {len(leaked)} uncancelled task(s)"


async def test_run_serializes_non_json_native_payload(one_agent):
    # A tool-result whose payload is a live non-JSON object serializes via
    # fallback=str instead of crashing the stream.
    events = [ToolResultStep(tool="t", call_id="c1", result=_NonJsonPayload("blob"))]
    one_agent(_FakeAgent(events))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert frames[0]["type"] == "tool_result_step"
    assert frames[0]["result"] == "non-json:blob"
    assert frames[-1] == {"type": "stream.end"}


async def test_run_terminates_with_stream_end(one_agent):
    one_agent(_FakeAgent([MessageFinal(text="done")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert frames[-1] == {"type": "stream.end"}


async def test_run_applies_from_tool_input_mapping(one_agent):
    agent = _RenamingAgent([MessageFinal(text="ok")])
    one_agent(agent)
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hey","count":2}'))
    await _collect(resp)
    # The route mapped the validated input through from_tool_input: prompt was
    # renamed to user_message, count passed through — not a raw body pass-through.
    assert agent.received_kwargs == {"user_message": "hey", "count": 2}


async def test_run_response_headers_mirror_interactions_stream(one_agent, monkeypatch, fake_client_ctx):
    one_agent(_FakeAgent([MessageFinal(text="ok")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    assert isinstance(resp, StreamingResponse)
    # The agents stream mirrors the interactions stream route's headers rather
    # than re-listing literals: derive the reference from the interactions stream
    # response itself. That route captures its tail cursor on the store connection
    # BEFORE returning the response, so wire the fake so the capture runs offline;
    # then assert the same media type and no-cache / keep-alive / no-buffering values.
    monkeypatch.setattr(interactions_router, "client_ctx", fake_client_ctx)
    reference = await interactions_router.stream(_make_get_request())
    assert isinstance(reference, StreamingResponse)
    assert resp.media_type == reference.media_type == "text/event-stream"
    for header in ("cache-control", "connection", "x-accel-buffering"):
        assert resp.headers[header] == reference.headers[header]
    await _collect(resp)  # drain so the run task finishes


async def test_run_agent_exception_yields_stream_error(one_agent):
    one_agent(_FakeAgent([ReasoningStep(text="oops")], raise_after=RuntimeError("boom")))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert frames[0]["type"] == "reasoning_step"
    assert frames[-1] == {"type": "stream.error", "message": "boom"}
    # No stream.end after an error — the error frame is the terminal one.
    assert not any(f["type"] == "stream.end" for f in frames)


class _CleanupFailingAgent(_FakeAgent):
    """Yields its scripted events, then its stream's own cleanup raises once the stream is closed."""

    def __init__(self, events: list[Any]) -> None:
        super().__init__(events)
        self.closed = False

    async def astream(self, **kwargs: Any):  # type: ignore[override]
        try:
            for event in self._events:
                yield event
        finally:
            self.closed = True
            raise RuntimeError("stream cleanup failed")


async def test_run_closes_the_agent_stream_inside_the_request(one_agent):
    # The drive reads the stream to its end and closes it inside the request, so its cleanup
    # runs there and a cleanup failure is the stream's terminal error frame.
    agent = _CleanupFailingAgent([MessageFinal(text="done")])
    one_agent(agent)
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert agent.closed is True
    assert frames[-1] == {"type": "stream.error", "message": "stream cleanup failed"}
    assert not any(f["type"] == "stream.end" for f in frames)


class _PlainIteratorAgent(_FakeAgent):
    """Streams its scripted events through a plain async iterator, which has no ``aclose``."""

    def astream(self, **kwargs: Any):  # type: ignore[override]
        events = iter(self._events)

        class _Events:
            def __aiter__(self) -> _Events:
                return self

            async def __anext__(self) -> Any:
                try:
                    return next(events)
                except StopIteration:
                    raise StopAsyncIteration from None

        return _Events()


async def test_run_drives_a_plain_async_iterator_stream_to_its_end(one_agent):
    # The contract types ``astream`` as an async iterator; one without ``aclose`` is driven to
    # its terminal and the stream ends clean.
    one_agent(_PlainIteratorAgent([MessageFinal(text="done")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames][-1] == "stream.end"
    assert not any(f["type"] == "stream.error" for f in frames)


async def test_run_turn_budget_expiry_is_the_stream_error(one_agent, monkeypatch):
    # The live-caller seam arms the turn budget over the drive: an agent still working when the
    # budget expires ends the stream on the typed turn-timeout error.
    monkeypatch.setenv("TAI_TURN_TIMEOUT_SECONDS", "0.05")
    reset_all_settings()
    try:
        agent = _FakeAgent([ReasoningStep(text="working")], block=True)
        one_agent(agent)
        resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
        frames = _data_frames(await _collect(resp))
    finally:
        monkeypatch.delenv("TAI_TURN_TIMEOUT_SECONDS")
        reset_all_settings()
    assert agent.cancelled is True
    assert frames[-1]["type"] == "stream.error"
    assert "turn timeout" in frames[-1]["message"]


async def test_run_disconnect_cancels_underlying_run(one_agent):
    agent = _FakeAgent(block=True)
    one_agent(agent)
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}', disconnect=True))
    await _collect(resp)
    # The disconnect monitor fired; the producer was cancelled, propagating
    # cancellation into astream — the abandoned run stopped.
    assert agent.cancelled is True


def _post_through_httpx(app: Starlette, path: str, body: bytes) -> str:
    async def post() -> str:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(path, content=body, headers={"content-type": "application/json"})
        assert resp.status_code == 200, resp.text
        return resp.text

    return asyncio.run(post())


def _post_through_starlette_testclient(app: Starlette, path: str, body: bytes) -> str:
    with TestClient(app) as client:
        resp = client.post(path, content=body, headers={"content-type": "application/json"})
    assert resp.status_code == 200, resp.text
    return resp.text


@pytest.mark.parametrize("post", [_post_through_httpx, _post_through_starlette_testclient])
def test_run_streams_to_its_end_through_a_real_asgi_client(one_agent, post):
    # The run door served as an ASGI app behind the stack's one ``receive``-wrapping
    # middleware: the client's own ``receive`` feeds the body read, the response's
    # disconnect listener and the run's disconnect monitor, and the finished run ends
    # the response without waiting for the client to drop. The client runs on a daemon
    # thread so a response that never ends fails the test at the deadline.
    one_agent(_FakeAgent([MessageFinal(text="done")]))
    app = Starlette(
        routes=[Route("/api/agents/{name}/runs", router.run_agent, methods=["POST"])],
        middleware=[Middleware(BodyLimitMiddleware)],
    )
    outcome: dict[str, Any] = {}

    def client() -> None:
        try:
            outcome["text"] = post(app, "/api/agents/faker/runs", b'{"prompt":"hi"}')
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=client, daemon=True)
    thread.start()
    thread.join(_MONITOR_STOP_TIMEOUT)
    assert not thread.is_alive(), "the response did not end after the run finished"
    if "error" in outcome:
        raise outcome["error"]
    text = outcome["text"]
    frames = _data_frames([f"{block}\n\n" for block in text.split("\n\n") if block])
    assert [f["type"] for f in frames] == ["message_final", "stream.end"]
    assert frames[0]["text"] == "done"


# -- run route: input / lookup errors ----------------------------------------


async def test_run_invalid_input_400(one_agent):
    one_agent(_FakeAgent())
    # Missing the required ``prompt`` field.
    resp = await router.run_agent(_make_run_request("faker", b'{"count":2}'))
    assert resp.status_code == 400
    assert "invalid agent input" in json.loads(bytes(resp.body))["error"]


async def test_run_invalid_json_body_400(one_agent):
    one_agent(_FakeAgent())
    resp = await router.run_agent(_make_run_request("faker", b"not json"))
    assert resp.status_code == 400
    assert json.loads(bytes(resp.body))["error"] == "invalid JSON body"


async def test_run_non_object_body_400(one_agent):
    one_agent(_FakeAgent())
    resp = await router.run_agent(_make_run_request("faker", b'"scalar"'))
    assert resp.status_code == 400


async def test_run_unknown_agent_404(one_agent):
    one_agent(_FakeAgent())
    resp = await router.run_agent(_make_run_request("ghost", b'{"prompt":"hi"}'))
    assert resp.status_code == 404
    assert "no such agent" in json.loads(bytes(resp.body))["error"]


async def test_run_rejects_unknown_input_field(one_agent):
    # A body key that is not a ``ToolInput`` field is a loud 400 naming it, never a
    # silent drop (pydantic's default ``extra="ignore"``).
    one_agent(_FakeAgent([MessageFinal(text="x")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi","bogus":1}'))
    assert resp.status_code == 400
    assert "unknown agent input field" in json.loads(bytes(resp.body))["error"]
    assert "bogus" in json.loads(bytes(resp.body))["error"]


# -- run route: SSE keep-alive ------------------------------------------------


async def test_run_emits_keepalive_between_idle_events(one_agent, monkeypatch):
    # An idle gap between two events emits a ``: keepalive`` comment frame (so a
    # proxy does not drop the connection) WITHOUT dropping either event at the
    # cancellation boundary — the persistent get-task invariant.
    monkeypatch.setattr(router, "_KEEPALIVE_SECONDS", 0.02)

    class _GatedAgent(_FakeAgent):
        async def astream(self, **kwargs: Any):  # type: ignore[override]
            self.received_kwargs = kwargs
            yield MessageDelta(text="first")
            # Idle longer than the keep-alive cadence so a keepalive frame fires
            # between the two events.
            await asyncio.sleep(0.12)
            yield MessageFinal(text="second")

    one_agent(_GatedAgent())
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    raw = await _collect(resp)

    assert any(frame.startswith(":") and "keepalive" in frame for frame in raw)
    frames = _data_frames(raw)
    assert [f["type"] for f in frames] == ["message_delta", "message_final", "stream.end"]
    assert frames[0]["text"] == "first"
    assert frames[1]["text"] == "second"


# -- run route: from_tool_input ValueError -----------------------------------


class _ConflictAgent(_FakeAgent):
    """``from_tool_input`` raises a plain ``ValueError`` on a conflicting input — the
    loud-400 path distinct from a pydantic ``ValidationError``."""

    @classmethod
    def from_tool_input(cls, validated: BaseModel) -> dict[str, Any]:
        raise ValueError("conflicting fields map to the same run kwarg")


async def test_run_from_tool_input_valueerror_400(one_agent):
    one_agent(_ConflictAgent([MessageFinal(text="ok")]))
    # The input validates against ``ToolInput``, but the mapping step rejects the
    # combination as a loud 400 rather than a silent drop.
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    assert resp.status_code == 400
    assert "invalid agent input" in json.loads(bytes(resp.body))["error"]


# -- run route: reserved bridge: thread namespace ----------------------------

# Any caller config steering a run into the reserved ``bridge:`` thread namespace —
# top-level or per judge/voter, on ``thread_id`` or ``checkpoint_id`` — is a loud 400.
_RESERVED_CONFIGS = [
    ("engine_options", "thread", "thread_id"),
    ("engine_options", "checkpoint", "checkpoint_id"),
    ("role_options", "thread", "thread_id"),
    ("role_options", "checkpoint", "checkpoint_id"),
]


@pytest.mark.parametrize(("config_field", "key", "named"), _RESERVED_CONFIGS)
async def test_run_rejects_caller_supplied_bridge_namespace(one_agent, config_field, key, named):
    one_agent(_ConfigAgent([MessageFinal(text="x")]))
    body = json.dumps({"prompt": "hi", config_field: {"scope": {key: "bridge:route:1.2.3.4"}}}).encode()
    resp = await router.run_agent(_make_run_request("faker", body))
    assert resp.status_code == 400
    error = json.loads(bytes(resp.body))["error"]
    assert error == f"{named} may not use the reserved 'bridge:' namespace"


async def test_run_allows_a_normal_thread_id(one_agent):
    # A thread id outside the reserved namespace is not the bridge's to protect — the
    # run streams as usual.
    one_agent(_ConfigAgent([MessageFinal(text="ok")]))
    body = json.dumps({"prompt": "hi", "engine_options": {"scope": {"thread": "user-42"}}}).encode()
    resp = await router.run_agent(_make_run_request("faker", body))
    frames = _data_frames(await _collect(resp))
    assert frames[-1] == {"type": "stream.end"}


# -- run route: the shared visit, one terminal frame per outcome kind --------


class _ChainRecordingAgent(_FakeAgent):
    """Records the ambient call chain seen inside its drive, so the door's PUSH frame is observable."""

    def __init__(self, events: list[Any] | None = None) -> None:
        super().__init__(events)
        self.chain: tuple[str, ...] | None = None

    async def astream(self, **kwargs: Any):  # type: ignore[override]
        self.chain = current_call_chain()
        async for event in super().astream(**kwargs):
            yield event


async def test_run_opens_the_push_frame_of_the_target_agent(one_agent):
    # The SSE door opens the outermost minting frame as a PUSH of the target agent's name,
    # so the run drives under a call chain rooted at the agent.
    agent = _ChainRecordingAgent([MessageFinal(text="ok")])
    one_agent(agent)
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    await _collect(resp)
    assert agent.chain == ("faker",)


class _BoundRecordingAgent(_FakeAgent):
    """Records whether its drive runs as a bounded run, so the door's bounded mark is observable."""

    def __init__(self, events: list[Any] | None = None) -> None:
        super().__init__(events)
        self.bounded: bool | None = None

    async def astream(self, **kwargs: Any):  # type: ignore[override]
        self.bounded = run_bound() is not None
        async for event in super().astream(**kwargs):
            yield event


@pytest.mark.parametrize(("timeout", "bounded"), [("5", True), (None, False)], ids=["armed", "unset"])
async def test_run_drives_the_agent_as_a_bounded_run_only_under_an_armed_turn_budget(
    one_agent, monkeypatch, timeout, bounded
):
    # The SSE door drives the agent through the live-caller seam, which arms the turn budget: under
    # a set budget the drive is a bounded run, so a fleet recycle a tool call starts there hands its
    # roll to the worker it acts for; with no budget the drive is unbounded and rolls inline.
    if timeout is None:
        monkeypatch.delenv("TAI_TURN_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("TAI_TURN_TIMEOUT_SECONDS", timeout)
    reset_all_settings()
    try:
        agent = _BoundRecordingAgent([MessageFinal(text="ok")])
        one_agent(agent)
        resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
        frames = _data_frames(await _collect(resp))
    finally:
        monkeypatch.delenv("TAI_TURN_TIMEOUT_SECONDS", raising=False)
        reset_all_settings()
    assert not any(f["type"] == "stream.error" for f in frames)
    assert agent.bounded is bounded


class _RunDeliveryRecordingAgent(_FakeAgent):
    """Records the ambient run-delivery id seen inside its drive, so the door's minting frame is observable."""

    def __init__(self, events: list[Any] | None = None) -> None:
        super().__init__(events)
        self.run_delivery_id: str | None = "unset"

    async def astream(self, **kwargs: Any):  # type: ignore[override]
        self.run_delivery_id = get_run_delivery_id()
        async for event in super().astream(**kwargs):
            yield event


async def test_run_drives_under_a_run_delivery_context(one_agent):
    # The SSE door's minting frame binds a run-delivery context whose id an async park captures —
    # the seam that makes a caller ask park-capable even though the live SSE receiver takes the
    # outcome inline and no out-of-band address is bound.
    agent = _RunDeliveryRecordingAgent([MessageFinal(text="ok")])
    one_agent(agent)
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    await _collect(resp)
    assert agent.run_delivery_id != "unset"
    assert agent.run_delivery_id is not None


async def test_run_finish_emits_the_final_frame_result(one_agent):
    # ``result``: a structured final is captured by the drive and re-emitted as a ``structured_final`` frame.
    one_agent(_FakeAgent([StructuredFinal(data={"answer": 7})]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["structured_final", "stream.end"]
    assert StructuredFinal.model_validate(frames[0]).data == {"answer": 7}


async def test_run_finish_emits_the_structured_final_a_message_final_precedes(one_agent):
    # The run's answer follows the terminal rule: a structured final wins over the message final before it.
    one_agent(_FakeAgent([MessageFinal(text="the text"), StructuredFinal(data={"answer": 7})]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["structured_final", "stream.end"]
    assert StructuredFinal.model_validate(frames[0]).data == {"answer": 7}


async def test_run_park_after_a_preamble_emits_the_suspended_frame(one_agent, monkeypatch):
    # A park wins over the message final before it.
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    one_agent(_FakeAgent([MessageFinal(text="one moment"), SuspendedFinal(interaction_ids=["i1"], thread_id="t1")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["suspended_final", "stream.end"]


async def test_run_reprompt_cap_outcome_emits_a_terminal_event_not_stream_error(one_agent):
    # A capped structured-output loop is a typed, non-fatal terminal: the drive captures it as the
    # run's ``result`` and re-emits it as its own event frame, then ``stream.end`` — never a
    # ``stream.error``.
    outcome = StructuredOutputUnresolvedFinal(schema_name="Answer", attempts=4, error="bad")
    one_agent(_FakeAgent([outcome]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["structured_output_unresolved_final", "stream.end"]
    assert StructuredOutputUnresolvedFinal.model_validate(frames[0]).attempts == 4


async def test_run_recursion_limit_outcome_emits_a_terminal_event(one_agent):
    one_agent(_FakeAgent([RecursionLimitFinal(limit=50)]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["recursion_limit_final", "stream.end"]
    assert RecursionLimitFinal.model_validate(frames[0]).limit == 50


async def test_run_user_park_emits_the_suspended_frame_parked(one_agent, monkeypatch):
    # ``parked``: an async ask to the USER surfaces as the suspended frame carrying the park's
    # interaction ids (the ``SuspendedFinal`` shape). With no caller ask in the run's parked
    # list, the whole park classifies as ``parked``.
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    one_agent(_FakeAgent([SuspendedFinal(interaction_ids=["i1", "i2"], thread_id="t1")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["suspended_final", "stream.end"]
    assert SuspendedFinal.model_validate(frames[0]).interaction_ids == ["i1", "i2"]


async def test_run_caller_ask_emits_the_asks_frame(one_agent, monkeypatch):
    # ``asks``: an async ask to the CALLER (the live SSE client) surfaces as the ask-entries frame,
    # NOT the suspended frame. ``visit`` classifies a caller ask (its store-backed caller/user split
    # is covered by the visit unit tests); the door maps a ``kind="asks"`` outcome to ``asks_final``.
    from tai42_contract.interactions import VisitOutcome

    entry = ParkedEntry(id="i1", status="asking", to="caller", question="pick?", answer_format="text")

    async def _fake_visit(*, start, **_kwargs) -> VisitOutcome:
        await start({})
        return VisitOutcome(action="started", cancelled=[], kind="asks", asks=[entry])

    monkeypatch.setattr("tai42_skeleton.interactions.visit.visit", _fake_visit)
    one_agent(_FakeAgent([SuspendedFinal(interaction_ids=["i1"], thread_id="t1")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["asks_final", "stream.end"]
    asks = AsksFinal.model_validate(frames[0]).asks
    assert [a["id"] for a in asks] == ["i1"]


async def test_run_caller_ask_classifies_from_the_park_itself_with_no_store(one_agent, monkeypatch):
    # The caller subset rides the park itself (``SuspendedFinal.caller_interaction_ids``), so the door
    # classifies a caller ask with the interaction store OFF — no parked-list read decides it.
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    one_agent(_FakeAgent([SuspendedFinal(interaction_ids=["i1"], caller_interaction_ids=["i1"], thread_id="t1")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["asks_final", "stream.end"]


async def test_run_interrupt_streams_and_ends_with_no_extra_terminal_frame(one_agent):
    # ``none``: an interrupt is NOT a park — it streams as ``interrupt_final`` and the drive ends
    # there, with no extra terminal frame before ``stream.end``.
    one_agent(_FakeAgent([InterruptFinal(interrupt_id="x1", payload={"opts": [1, 2]}, reason="choose")]))
    resp = await router.run_agent(_make_run_request("faker", b'{"prompt":"hi"}'))
    frames = _data_frames(await _collect(resp))
    assert [f["type"] for f in frames] == ["interrupt_final", "stream.end"]
    assert InterruptFinal.model_validate(frames[0]).interrupt_id == "x1"


def test_agent_run_request_models_carry_no_extras_field() -> None:
    # ``extras`` is an in-process seam keyword only: no request field on the SSE doors can set it,
    # and the direct run-tool / submit request models expose only tool_name/arguments/subject.
    from tai42_skeleton.operations.tool_runs.models import ToolRunSubmission
    from tai42_skeleton.operations.tools import RunToolRequest

    assert "extras" not in RunToolRequest.model_fields
    assert "extras" not in ToolRunSubmission.model_fields
    assert set(RunToolRequest.model_fields) == {"tool_name", "arguments", "subject"}
    assert set(ToolRunSubmission.model_fields) == {"tool_name", "arguments", "subject"}


async def test_run_subject_query_deposits_the_api_state_context(one_agent, monkeypatch):
    # The SSE door reads its subject off the query and deposits the ``door="api"`` state context, so
    # the drive runs under the caller's named subject (an async park would index there).
    from tai42_skeleton.states.context import current_state_context

    seen: dict[str, Any] = {}

    class _SubjectRecordingAgent(_FakeAgent):
        async def astream(self, **kwargs: Any):  # type: ignore[override]
            ctx = current_state_context()
            seen["door"] = ctx.door if ctx is not None else None
            seen["by_kind"] = dict(ctx.candidates.by_kind) if ctx is not None else None
            async for event in super().astream(**kwargs):
                yield event

    one_agent(_SubjectRecordingAgent([MessageFinal(text="ok")]))
    request = _make_run_request("faker", b'{"prompt":"hi"}')
    request.scope["query_string"] = b"subject_kind=thread&subject_key=t-1&subject_target=faker"
    resp = await router.run_agent(request)
    await _collect(resp)
    assert seen["door"] == "api"
    assert seen["by_kind"] == {"thread": "t-1"}


async def test_run_subject_query_partial_is_a_400(one_agent):
    one_agent(_FakeAgent([MessageFinal(text="ok")]))
    request = _make_run_request("faker", b'{"prompt":"hi"}')
    request.scope["query_string"] = b"subject_kind=thread"
    resp = await router.run_agent(request)
    assert resp.status_code == 400


async def test_run_drains_the_named_subject_once_at_its_visit(one_agent, monkeypatch):
    from .._drain_spy import spy_on_drains, subject_key

    spy = spy_on_drains(monkeypatch)
    one_agent(_FakeAgent([MessageFinal(text="ok")]))
    request = _make_run_request("faker", b'{"prompt":"hi"}')
    request.scope["query_string"] = b"subject_kind=thread&subject_key=t-1&subject_target=faker"
    resp = await router.run_agent(request)
    frames = _data_frames(await _collect(resp))
    assert frames[-1]["type"] == "stream.end"
    assert spy.keys == [[subject_key("agent", "faker", "thread", "t-1")]]


async def test_run_on_a_held_subject_ends_with_one_stream_error_naming_the_save(one_agent, monkeypatch):
    from tai42_contract.states.errors import StatePendingSaveFailedError

    from tai42_skeleton.states.outbox import drain as drain_mod

    message = "subject agent/faker/thread/t-1 has a failed pending save 17; an operator must retry or discard it"

    async def _refuse(service: Any, keys: Any, deadline: float, *, applying: Any = None) -> None:
        raise StatePendingSaveFailedError(message, save_id="17")

    monkeypatch.setattr(drain_mod, "_states_on", lambda: True)
    monkeypatch.setattr(drain_mod, "drain_subjects", _refuse)
    monkeypatch.setattr(drain_mod, "live_states_service", lambda: None)
    agent = one_agent(_FakeAgent([MessageFinal(text="ok")]))
    request = _make_run_request("faker", b'{"prompt":"hi"}')
    request.scope["query_string"] = b"subject_kind=thread&subject_key=t-1&subject_target=faker"
    resp = await router.run_agent(request)
    assert resp.status_code == 200  # the stream had started
    frames = _data_frames(await _collect(resp))
    assert frames == [{"type": "stream.error", "message": message}]
    assert agent.received_kwargs is None  # no run started


# -- run route: the disconnect monitor -----------------------------------------


async def test_disconnect_monitor_stops_when_cancelled_while_it_reads_the_connection():
    # The stream cancels its disconnect monitor once the run has ended, and then awaits it:
    # a monitor that outlived that cancellation would hold the finished stream open until
    # the client hung up. The cancellation here lands while the monitor is reading the
    # connection (a live client: the read blocks, as a real server's does), and must stop it.
    entered = asyncio.Event()

    async def receive() -> dict:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable: the live connection never reports a message")

    scope = {"type": "http", "method": "POST", "path": "/api/agents/faker/runs", "headers": [], "query_string": b""}
    monitor = asyncio.ensure_future(router._wait_until_disconnected(Request(scope, receive)))
    await entered.wait()
    monitor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(monitor, _MONITOR_STOP_TIMEOUT)


async def test_disconnect_monitor_returns_when_the_client_disconnects():
    async def receive():
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/api/agents/faker/runs", "headers": [], "query_string": b""}
    await asyncio.wait_for(router._wait_until_disconnected(Request(scope, receive)), _MONITOR_STOP_TIMEOUT)


async def test_disconnect_monitor_raises_on_a_message_the_asgi_contract_does_not_allow():
    # After the request body only ``http.disconnect`` may arrive; any other message is a
    # server fault the monitor raises instead of reading it as a live or a gone client.
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/api/agents/faker/runs", "headers": [], "query_string": b""}
    with pytest.raises(RuntimeError, match=r"only 'http\.disconnect' may follow it"):
        await router._wait_until_disconnected(Request(scope, receive))


# The longest a test waits for the disconnect monitor to stop before failing.
_MONITOR_STOP_TIMEOUT = 5.0
