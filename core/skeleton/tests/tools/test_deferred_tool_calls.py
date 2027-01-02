"""The ``tool`` deferred-call kind: capture in the caller's context, a run under that context after the reply."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp import FastMCP
from fastmcp.tools.base import Tool
from mcp.types import CallToolResult, TextContent
from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.errors import error_kind
from tai42_contract.interactions import (
    AskAnswer,
    CallerAskLanding,
    InteractionResponse,
    SuspendedInteraction,
    declare_holder_caller_ask_landing,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.monitoring import (
    MonitoringLevel,
    RunAttribution,
    SpanKind,
    TraceContext,
    get_ambient_trace_context,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PRESET_KIND
from tai42_contract.retry import RetryLevel
from tai42_contract.secrets import SecretValue, mask_secrets
from tai42_contract.states.errors import DeferredCallRefusedError
from tai42_contract.states.models import StateContext, SubjectCandidates
from tai42_contract.tools import RunDelivery, run_delivery, tool_call_frame
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app.instance import app
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.authz.execution_identity import (
    capture_fire_identity,
    get_execution_identity,
    reset_execution_identity,
    set_execution_identity,
)
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, CallerIdentity
from tai42_skeleton.authz.refusals import IdentityAuthorityError, IdentityBindError
from tai42_skeleton.connectors.structured_errors import CONNECTOR_ERROR_PREFIX
from tai42_skeleton.interactions import continuation_frame
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.states.outbox.calls import DeferredCallNotStartedError, deferred_call_kind
from tai42_skeleton.tools import deferred as deferred_mod
from tai42_skeleton.tools.attribution import get_run_attribution, run_attribution
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.binding.resolution import _ResolutionMixin
from tai42_skeleton.tools.dispatch_scope import DispatchScope
from tai42_skeleton.tools.run_value import serialize_tool_result
from tai42_skeleton.tools.stage_frames import current_record_frames, record_frame, run_record_frames
from tai42_skeleton.tools.turn_budget import turn_budget

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.caller_identity import hold_keys_without_store
from .._fakes.recording_monitoring import RecordingMonitoring
from .._fakes.refused_entry import RefusedEntry
from .._interactions_store import await_add_event, configure_interactions_store, wire_ask_client

_TRACE = "a" * 32
_CALLER_SPAN = "b" * 16
_DEFERRED_SPAN = "c" * 16

_CTX = StateContext(
    door="api:conversations-messages",
    candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={}),
    thread="t1",
    actor="alice",
)

#: A captured call that carries nothing of its caller.
_ECHO: dict[str, Any] = {
    "tool": "echo",
    "arguments": {},
    "retry": "never_reached",
    "identity": None,
    "record_frames": [],
}

_ECHO_PARAMETERS = {
    "type": "object",
    "properties": {"x": {"type": "integer"}, "key": {"type": "string", "writeOnly": True}},
}


class _Tools:
    def __init__(self, known: dict[str, Any], result: Any = None) -> None:
        self.known = known
        self.result = result
        self.runs: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self.body: Callable[..., Awaitable[Any]] | None = None

    async def get_tool(self, name: str) -> Any:
        if name not in self.known:
            raise UnknownToolError(name)
        return self.known[name]

    async def resolve_door_target(self, name: str) -> Any:
        return self.known.get(name)

    recorded_arguments = _ResolutionMixin.recorded_arguments
    declared_turn_timeout = _ResolutionMixin.declared_turn_timeout

    async def run_tool(
        self, name: str, arguments: dict[str, Any], *, extras: Any = None, door_call: Any, retry: RetryLevel
    ) -> Any:
        trace = get_ambient_trace_context()
        self.runs.append(
            {
                "name": name,
                "arguments": arguments,
                "extras": dict(extras or {}),
                "retry": retry,
                "identity": get_execution_identity(),
                "principal": acting_principal(),
                "attribution": get_run_attribution(),
                "context": current_state_context(),
                "trace": trace,
                "record_frames": current_record_frames(),
            }
        )
        if self.error is not None:
            raise self.error
        tool = Tool.from_function(self.body or self._answer, name=name)
        with tool_call_frame(name):
            async with turn_budget(name, self.declared_turn_timeout):
                returned = await door_call.invoke(tool, arguments)
        value = serialize_tool_result(returned)
        await door_call.settle(DispatchScope(), None, returned, value)
        return value

    async def _answer(self, x: int | None = None, key: str | None = None) -> Any:
        return self.result


class _Interactions:
    def __init__(self, kind: str) -> None:
        self.kind = kind

    async def normalise_started(self, value: Any) -> Any:
        return SimpleNamespace(kind=self.kind, result=value)

    def current_fire_identity(self) -> tuple[str, str] | None:
        user_id, fingerprint = capture_fire_identity()
        return None if user_id is None else (user_id, fingerprint)

    def run_record_frames(self) -> tuple[RecordFrame, ...]:
        return run_record_frames()


@pytest.fixture
def tools(recording_monitoring: RecordingMonitoring, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Tools]:
    registry = _Tools({"echo": SimpleNamespace(meta={}, parameters=_ECHO_PARAMETERS)})
    monitoring = SimpleNamespace(active=recording_monitoring)
    process_app = SimpleNamespace(fastmcp=FastMCP("test"), _tool_binding=registry)
    monkeypatch.setattr("tai42_skeleton.app.instance._app", process_app)
    with tai42_app.bound(SimpleNamespace(tools=registry, interactions=_Interactions("result"), monitoring=monitoring)):
        yield registry


async def _capture_under_the_callers_span(
    recording_monitoring: RecordingMonitoring,
    kind: deferred_mod.ToolCallKind,
    arguments: dict[str, Any] | None = None,
) -> dict:
    writer = recording_monitoring.writer
    writer.active_trace_id = _TRACE
    writer.next_span_id = _CALLER_SPAN
    with writer.start_span(name="caller", kind=SpanKind.TOOL):
        payload = await kind.capture(
            "echo", {"x": 1} if arguments is None else arguments, retry=RetryLevel.NEVER_REACHED
        )
    writer.active_trace_id = None
    writer.next_span_id = _DEFERRED_SPAN
    return payload


@pytest.fixture
def bound_binds(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []

    @asynccontextmanager
    async def _bind(user_id: str, *, bound_fingerprint: str, door: str, owner=None):
        seen.append((user_id, bound_fingerprint))
        token = set_execution_identity(CallerIdentity(user_id=user_id, key_fingerprint=bound_fingerprint))
        try:
            yield
        finally:
            reset_execution_identity(token)

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _bind)
    return seen


def test_the_tool_kind_is_registered_at_import() -> None:
    assert isinstance(deferred_call_kind("tool"), deferred_mod.ToolCallKind)


async def test_capture_records_the_callers_identity_attribution_context_and_trace(
    tools: _Tools, bound_binds: list, recording_monitoring: RecordingMonitoring
) -> None:
    kind = deferred_mod.ToolCallKind()
    token = set_execution_identity(CallerIdentity(user_id="key-1", key_fingerprint="fp-1"))
    try:
        with run_attribution(RunAttribution(user_id="u", tags=["t"])), state_context(_CTX):
            payload = await _capture_under_the_callers_span(recording_monitoring, kind)
    finally:
        reset_execution_identity(token)
    assert payload == {
        "tool": "echo",
        "arguments": {"x": 1},
        "identity": ["key-1", "fp-1"],
        "attribution": RunAttribution(user_id="u", tags=["t"]).model_dump(mode="json"),
        "state_context": _CTX.model_dump(mode="json"),
        "record_frames": [],
        "retry": "never_reached",
        "trace_id": _TRACE,
        "parent_span_id": _CALLER_SPAN,
    }
    assert capture_fire_identity() == (None, "")


async def test_apply_runs_the_tool_under_the_captured_identity_and_context(
    tools: _Tools, bound_binds: list, recording_monitoring: RecordingMonitoring
) -> None:
    kind = deferred_mod.ToolCallKind()
    token = set_execution_identity(CallerIdentity(user_id="key-1", key_fingerprint="fp-1"))
    try:
        with run_attribution(RunAttribution(user_id="u")), state_context(_CTX):
            payload = await _capture_under_the_callers_span(recording_monitoring, kind)
    finally:
        reset_execution_identity(token)
    await kind.apply(payload, idempotency_key="7:0")
    (run,) = tools.runs
    assert run["name"] == "echo"
    assert run["arguments"] == {"x": 1}
    assert run["extras"] == {"tai42/idempotency_key": "7:0"}
    assert run["identity"].user_id == "key-1"
    assert run["attribution"] == RunAttribution(user_id="u")
    # The captured context is re-deposited under the continuation door, the rest of it kept.
    assert run["context"] == _CTX.model_copy(update={"door": CONTINUATION_DOOR.name})
    assert run["trace"] == TraceContext(trace_id=_TRACE, parent_span_id=_DEFERRED_SPAN)
    assert bound_binds == [("key-1", "fp-1")]
    assert get_execution_identity() is None
    assert current_state_context() is None


async def test_a_deferred_call_runs_under_the_records_it_was_deferred_under(
    tools: _Tools, execution_gate_off: None
) -> None:
    kind = deferred_mod.ToolCallKind()
    with record_frame(PRESET_KIND, "outer"), record_frame(PRESET_KIND, "inner"):
        under_records = await kind.capture("echo", {}, retry=RetryLevel.NEVER_REACHED)
    under_none = await kind.capture("echo", {}, retry=RetryLevel.NEVER_REACHED)
    with record_frame(PRESET_KIND, "around"):
        # The stored call is read back from its JSON.
        await kind.apply(json.loads(json.dumps(under_records)), idempotency_key="1:0")
        await kind.apply(json.loads(json.dumps(under_none)), idempotency_key="1:1")
        assert [frame.name for frame in current_record_frames()] == ["around"]
    assert [run["record_frames"] for run in tools.runs] == [
        (RecordFrame(kind=PRESET_KIND.key, name="outer"), RecordFrame(kind=PRESET_KIND.key, name="inner")),
        (),
    ]


async def test_a_call_captured_with_no_identity_fails_with_the_continuation_doors_text(
    tools: _Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_execution_gate(monkeypatch, enable=True)
    kind = deferred_mod.ToolCallKind()
    payload = await kind.capture("echo", {}, retry=RetryLevel.NEVER_REACHED)
    assert payload["identity"] is None
    with pytest.raises(DeferredCallNotStartedError) as refused:
        await kind.apply(payload, idempotency_key="1:0")
    assert isinstance(refused.value.failure, IdentityBindError)
    assert str(refused.value) == "the continuation door's identity cannot be bound: it names no key"
    assert tools.runs == []


async def test_applied_the_call_runs_inside_one_deferred_call_span_under_the_captured_span(
    tools: _Tools, recording_monitoring: RecordingMonitoring, execution_gate_off: None
) -> None:
    kind = deferred_mod.ToolCallKind()
    tools.result = {"y": 2}
    payload = await _capture_under_the_callers_span(recording_monitoring, kind)
    await kind.apply(payload, idempotency_key="1:0")
    assert [s["name"] for s in recording_monitoring.writer.spans] == ["caller", "deferred-call:echo"]
    deferred = recording_monitoring.writer.spans[1]
    assert deferred["name"] == "deferred-call:echo"
    assert deferred["kind"] is SpanKind.CHAIN
    assert deferred["trace_context"] == TraceContext(trace_id=_TRACE, parent_span_id=_CALLER_SPAN)
    assert deferred["input"] == {"x": 1}
    assert [u["output"] for u in deferred["span"].updates] == [{"y": 2}]
    assert deferred["span"].ended
    assert tools.runs[0]["trace"] == TraceContext(trace_id=_TRACE, parent_span_id=_DEFERRED_SPAN)
    assert get_ambient_trace_context() is None


async def test_the_deferred_call_span_holds_a_marked_argument_wrapped_and_the_call_runs_on_it_as_given(
    tools: _Tools, recording_monitoring: RecordingMonitoring, execution_gate_off: None
) -> None:
    kind = deferred_mod.ToolCallKind()
    arguments = {"x": 1, "key": "s3cr3t"}
    payload = await _capture_under_the_callers_span(recording_monitoring, kind, arguments)
    await kind.apply(payload, idempotency_key="1:0")
    assert mask_secrets(recording_monitoring.writer.spans[1]["input"]) == {"x": 1, "key": "[secret]"}
    assert [run["arguments"] for run in tools.runs] == [arguments]


@pytest.mark.parametrize("started", [True, False])
async def test_a_failure_tells_whether_the_tool_had_started_and_leaves_the_deferred_call_span_at_error(
    tools: _Tools, recording_monitoring: RecordingMonitoring, execution_gate_off: None, started: bool
) -> None:
    boom = RuntimeError("target boom")

    async def raising(x: int) -> None:
        raise boom

    kind = deferred_mod.ToolCallKind()
    payload = await _capture_under_the_callers_span(recording_monitoring, kind)
    if started:
        tools.body = raising
    else:
        tools.error = boom
    with pytest.raises(RuntimeError if started else DeferredCallNotStartedError, match="target boom") as raised:
        await kind.apply(payload, idempotency_key="1:0")
    failed = raised.value.failure if isinstance(raised.value, DeferredCallNotStartedError) else raised.value
    assert failed is boom
    deferred = recording_monitoring.writer.spans[-1]
    assert deferred["input"] == {"x": 1}
    assert [(u["output"], u["level"], u["status_message"]) for u in deferred["span"].updates] == [
        (None, MonitoringLevel.ERROR, "target boom")
    ]
    assert deferred["span"].ended


def _error_result(text: str) -> CallToolResult:
    """A failed call's result, as a mounted tool's body returns it."""
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


def _structured(**payload: Any) -> str:
    return f"{CONNECTOR_ERROR_PREFIX}{json.dumps(payload)}"


_FOREIGN_KIND = _structured(code="mcp_dispatch_failed", message="failed", error_kind="exhausted")
_NO_KIND = _structured(code="token_expired", message="expired")


@pytest.mark.parametrize(
    ("answered", "text", "kind"),
    [
        (
            _structured(code="c", message="the upstream is down", error_kind="unavailable"),
            "the upstream is down",
            "unavailable",
        ),
        (_structured(code="c", message="too slow", error_kind="timed_out"), "too slow", "timed_out"),
        ("refused by the tool", "refused by the tool", "unknown"),
        (_FOREIGN_KIND, _FOREIGN_KIND, "unknown"),
        (_NO_KIND, _NO_KIND, "unknown"),
    ],
    ids=["unavailable", "timed out", "the tool's own refusal", "a kind the enum does not hold", "no kind"],
)
async def test_an_error_result_fails_the_call_with_its_text_and_kind_inside_the_span(
    tools: _Tools,
    recording_monitoring: RecordingMonitoring,
    execution_gate_off: None,
    answered: str,
    text: str,
    kind: str,
) -> None:
    call = deferred_mod.ToolCallKind()
    tools.result = _error_result(answered)
    payload = await _capture_under_the_callers_span(recording_monitoring, call)
    with pytest.raises(deferred_mod.DeferredCallErrorResultError) as raised:
        await call.apply(payload, idempotency_key="1:0")
    message = f"tool 'echo' answered an error: {text}"
    assert str(raised.value) == message
    assert error_kind(raised.value) == kind
    deferred = recording_monitoring.writer.spans[-1]
    assert deferred["name"] == "deferred-call:echo"
    assert [(u["output"], u["level"], u["status_message"]) for u in deferred["span"].updates] == [
        (None, MonitoringLevel.ERROR, message)
    ]


async def test_a_payload_with_no_trace_opens_no_span(
    tools: _Tools, recording_monitoring: RecordingMonitoring, execution_gate_off: None
) -> None:
    kind = deferred_mod.ToolCallKind()
    payload = await kind.capture("echo", {}, retry=RetryLevel.NEVER_REACHED)
    assert (payload["trace_id"], payload["parent_span_id"]) == (None, None)
    await kind.apply(payload, idempotency_key="1:0")
    assert recording_monitoring.writer.spans == []
    assert tools.runs[0]["trace"] is None


async def test_a_revoked_key_refuses_the_call_loudly(tools: _Tools, monkeypatch: pytest.MonkeyPatch) -> None:
    revoked = RefusedEntry(lambda: PermissionDeniedError("the key was rotated"))
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", lambda *_args, **_kwargs: revoked)
    kind = deferred_mod.ToolCallKind()
    with pytest.raises(DeferredCallNotStartedError, match="rotated") as refused:
        await kind.apply(_ECHO | {"identity": ["key-1", "fp-1"]}, idempotency_key="1:0")
    assert isinstance(refused.value.failure, PermissionDeniedError)
    assert tools.runs == []


async def test_a_key_the_builder_refuses_fails_the_call_with_the_continuation_doors_text(
    tools: _Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _disabled(runs_as: str, *, bound_fingerprint: str, version: int | None = None) -> CallerIdentity:
        raise IdentityAuthorityError("access denied", principal=runs_as, defect="is disabled", noun="key")

    set_execution_gate(monkeypatch, enable=True)
    hold_keys_without_store(monkeypatch)
    monkeypatch.setattr(execution_module, "build_execution_identity", _disabled)
    kind = deferred_mod.ToolCallKind()
    with pytest.raises(DeferredCallNotStartedError) as refused:
        await kind.apply(_ECHO | {"identity": ["key-1", "fp-1"]}, idempotency_key="1:0")
    assert isinstance(refused.value.failure, IdentityBindError)
    assert str(refused.value) == "the continuation door's identity cannot be bound: its key is disabled"
    assert tools.runs == []


async def test_a_call_captured_with_access_control_off_rebinds_as_the_deployment(
    tools: _Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_execution_gate(monkeypatch, enable=False)
    kind = deferred_mod.ToolCallKind()
    async with execution_module.bind_execution_identity(None, bound_fingerprint=None, door="api", owner=None):
        payload = await kind.capture("echo", {}, retry=RetryLevel.NEVER_REACHED)
    assert payload["identity"] == [DEPLOYMENT_PRINCIPAL, ""]

    await kind.apply(payload, idempotency_key="1:0")

    (run,) = tools.runs
    assert run["identity"] == DEPLOYMENT_IDENTITY
    assert run["principal"] == DEPLOYMENT_PRINCIPAL


async def test_a_call_that_parks_is_refused(
    tools: _Tools, monkeypatch: pytest.MonkeyPatch, execution_gate_off: None
) -> None:
    kind = deferred_mod.ToolCallKind()
    with (
        tai42_app.bound(SimpleNamespace(tools=tools, interactions=_Interactions("parked"))),
        pytest.raises(DeferredCallRefusedError, match="deferred call 'echo' parked; a call after the reply"),
    ):
        await kind.apply(_ECHO, idempotency_key="1:0")


@pytest.mark.parametrize("outcome", ["asks", "parked"])
async def test_a_refused_parked_call_leaves_the_deferred_call_span_at_error_with_no_output(
    tools: _Tools, recording_monitoring: RecordingMonitoring, outcome: str, execution_gate_off: None
) -> None:
    kind = deferred_mod.ToolCallKind()
    payload = await _capture_under_the_callers_span(recording_monitoring, kind)
    message = "deferred call 'echo' parked; a call after the reply cannot wait for an answer"
    with (
        tai42_app.bound(
            SimpleNamespace(
                tools=tools,
                interactions=_Interactions(outcome),
                monitoring=SimpleNamespace(active=recording_monitoring),
            )
        ),
        pytest.raises(DeferredCallRefusedError, match=message),
    ):
        await kind.apply(payload, idempotency_key="1:0")
    deferred = recording_monitoring.writer.spans[-1]
    assert deferred["name"] == "deferred-call:echo"
    assert deferred["input"] == {"x": 1}
    assert [(u["output"], u["level"], u["status_message"]) for u in deferred["span"].updates] == [
        (None, MonitoringLevel.ERROR, message)
    ]
    assert deferred["span"].ended


async def test_capture_refuses_an_unknown_tool_and_arguments_that_are_not_plain_json(tools: _Tools) -> None:
    kind = deferred_mod.ToolCallKind()
    with pytest.raises(DeferredCallRefusedError, match="deferred call names unknown tool 'nope'"):
        await kind.capture("nope", {}, retry=RetryLevel.NEVER_REACHED)
    with pytest.raises(
        DeferredCallRefusedError, match="deferred call to 'echo' carries arguments that are not plain JSON"
    ):
        await kind.capture("echo", {"secret": SecretValue("s")}, retry=RetryLevel.NEVER_REACHED)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
async def test_capture_refuses_a_number_json_cannot_carry(tools: _Tools, value: float) -> None:
    kind = deferred_mod.ToolCallKind()
    with pytest.raises(
        DeferredCallRefusedError, match="deferred call to 'echo' carries arguments that are not plain JSON"
    ):
        await kind.capture("echo", {"rows": [{"average": value}]}, retry=RetryLevel.NEVER_REACHED)


async def test_each_capture_keeps_the_arguments_as_they_stood(tools: _Tools) -> None:
    kind = deferred_mod.ToolCallKind()
    arguments: dict[str, Any] = {"to": {"name": ""}}
    payloads = []
    for name in ("alice", "bob"):
        arguments["to"]["name"] = name
        payloads.append(await kind.capture("echo", arguments, retry=RetryLevel.NEVER_REACHED))
    assert [payload["arguments"] for payload in payloads] == [{"to": {"name": "alice"}}, {"to": {"name": "bob"}}]


async def test_a_turn_budget_never_cuts_a_deferred_call(
    tools: _Tools, monkeypatch: pytest.MonkeyPatch, execution_gate_off: None
) -> None:
    ended: list[str] = []

    async def longer_than_the_budget() -> str:
        await asyncio.sleep(0.2)
        ended.append("ended")
        return "done"

    monkeypatch.setenv("TAI_TURN_TIMEOUT_SECONDS", "0.05")
    reset_all_settings()
    tools.body = longer_than_the_budget
    await deferred_mod.ToolCallKind().apply(_ECHO, idempotency_key="1:0")
    assert ended == ["ended"]


@pytest.fixture
def questions(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> Iterator[InteractionStore]:
    """The store the asks of a deferred call are written to, a resuming driver bound around the call."""
    configure_interactions_store(monkeypatch)
    wire_ask_client(monkeypatch, fake_client_ctx)
    token = set_resume_continuation_tool("resume_tool")
    yield InteractionStore(helper_module.interactions_settings().key_prefix)
    reset_resume_continuation_tool(token)


async def _ask_and_park(**asked: Any) -> Any:
    return await ask("proceed?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1), **asked)


@pytest.mark.parametrize("to", ["user", "caller"])
async def test_a_deferred_call_that_would_park_on_a_question_is_refused_before_it_is_asked(
    tools: _Tools, questions: InteractionStore, fake_redis: Any, execution_gate_off: None, to: str
) -> None:
    tools.body = lambda: _ask_and_park(to=to)
    with pytest.raises(DeferredCallRefusedError, match="deferred call 'echo' parked; a call after the reply"):
        await deferred_mod.ToolCallKind().apply(_ECHO, idempotency_key="1:0")
    assert await fake_redis.xrange(questions.events_key) == []
    assert await questions.count_open(fake_redis) == 0


async def test_a_deferred_call_that_waits_for_its_answer_asks(
    tools: _Tools, questions: InteractionStore, fake_redis: Any, execution_gate_off: None
) -> None:
    answers: list[Any] = []

    async def ask_and_wait() -> None:
        answers.append(await ask("proceed?", timeout=5))

    async def answer() -> None:
        interaction_id, group_id = await await_add_event(fake_redis, questions)
        response = InteractionResponse(
            interaction_id=interaction_id, answer="yes", answered_by="alice", answered_at=datetime.now(UTC)
        )
        await questions.record_answer(fake_redis, response, group_id, reply_ttl=60)

    tools.body = ask_and_wait
    await asyncio.gather(deferred_mod.ToolCallKind().apply(_ECHO, idempotency_key="1:0"), answer())
    assert answers == [AskAnswer(answer="yes", reply_to=None, params=None)]


async def test_a_run_inside_a_deferred_call_asks_the_run_that_holds_it(
    tools: _Tools, questions: InteractionStore, execution_gate_off: None
) -> None:
    held: list[Any] = []

    async def hold_a_run_that_asks() -> None:
        with declare_holder_caller_ask_landing(CallerAskLanding(can_land=True, label="holder")):
            held.append(await _ask_and_park(to="caller"))

    tools.body = hold_a_run_that_asks
    await deferred_mod.ToolCallKind().apply(_ECHO, idempotency_key="1:0")
    assert [type(parked) for parked in held] == [SuspendedInteraction]


async def test_a_stored_run_a_deferred_call_wakes_may_park_again(
    tools: _Tools, questions: InteractionStore, execution_gate_off: None
) -> None:
    woken: list[Any] = []

    async def wake_a_stored_run() -> None:
        with run_delivery(RunDelivery("stored-run", None)):
            woken.append(await _ask_and_park())

    tools.body = wake_a_stored_run
    await deferred_mod.ToolCallKind().apply(_ECHO, idempotency_key="1:0")
    assert [type(parked) for parked in woken] == [SuspendedInteraction]


@pytest.mark.parametrize("retry", list(RetryLevel))
async def test_the_call_runs_at_the_retry_level_it_was_deferred_at(
    tools: _Tools, execution_gate_off: None, retry: RetryLevel
) -> None:
    kind = deferred_mod.ToolCallKind()
    payload = await kind.capture("echo", {}, retry=retry)
    # The stored call is read back from its JSON.
    await kind.apply(json.loads(json.dumps(payload)), idempotency_key="1:0")
    assert [run["retry"] for run in tools.runs] == [retry]


@pytest.mark.usefixtures("door_context", "as_the_platform")
@pytest.mark.parametrize(
    ("retry", "attempts"),
    [(RetryLevel.NOT_KNOWN, 1), (RetryLevel.RETURNED_FAILURE, 2)],
    ids=["not admitted", "admitted"],
)
def test_a_call_whose_first_attempt_failed_succeeds_on_the_second_its_level_admits(
    execution_gate_off: None, retry: RetryLevel, attempts: int
) -> None:
    keys: list[Any] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def fails_once() -> CallToolResult | str:
                """A tool whose first call answers a failure."""
                keys.append(tai42_app.tools.extras()["tai42/idempotency_key"])
                return _error_result("busy") if len(keys) == 1 else "done"

            kind = deferred_mod.ToolCallKind()
            payload = await kind.capture("fails_once", {}, retry=retry)
            with (
                nullcontext()
                if attempts == 2
                else pytest.raises(deferred_mod.DeferredCallErrorResultError, match="answered an error: busy")
            ):
                await kind.apply(payload, idempotency_key="7:0")

    asyncio.run(run())
    assert keys == ["7:0"] * attempts


async def test_a_stored_call_without_its_retry_choice_runs_no_tool(tools: _Tools, execution_gate_off: None) -> None:
    stored = {name: value for name, value in _ECHO.items() if name != "retry"}
    with pytest.raises(DeferredCallNotStartedError) as refused:
        await deferred_mod.ToolCallKind().apply(stored, idempotency_key="1:0")
    assert isinstance(refused.value.failure, KeyError)
    assert str(refused.value) == "'retry'"
    assert tools.runs == []
