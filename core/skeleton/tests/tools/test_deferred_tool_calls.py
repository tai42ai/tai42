"""The ``tool`` deferred-call kind: capture in the caller's context, a run under that context after the reply."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent
from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.errors import error_kind
from tai42_contract.monitoring import (
    MonitoringLevel,
    RunAttribution,
    SpanKind,
    TraceContext,
    get_ambient_trace_context,
)
from tai42_contract.secrets import SecretValue
from tai42_contract.states.errors import DeferredCallRefusedError
from tai42_contract.states.models import StateContext, SubjectCandidates

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.authz.execution import IdentityAuthorityError, IdentityBindError
from tai42_skeleton.authz.execution_identity import (
    capture_fire_identity,
    get_execution_identity,
    reset_execution_identity,
    set_execution_identity,
)
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, CallerIdentity
from tai42_skeleton.connectors.token_injection import CONNECTOR_ERROR_PREFIX
from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR
from tai42_skeleton.operations import PermissionDeniedError
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.states.outbox.calls import deferred_call_kind
from tai42_skeleton.tools import deferred as deferred_mod
from tai42_skeleton.tools.attribution import get_run_attribution, run_attribution
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.dispatch_scope import DispatchScope
from tai42_skeleton.tools.run_value import serialize_tool_result

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.caller_identity import hold_keys_without_store
from .._fakes.recording_monitoring import RecordingMonitoring

_TRACE = "a" * 32
_CALLER_SPAN = "b" * 16
_DEFERRED_SPAN = "c" * 16

_CTX = StateContext(
    door="api:conversations-messages",
    candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={}),
    thread="t1",
    actor="alice",
)


class _Tools:
    def __init__(self, known: dict[str, Any], result: Any = None) -> None:
        self.known = known
        self.result = result
        self.runs: list[dict[str, Any]] = []
        self.error: Exception | None = None

    async def get_tool(self, name: str) -> Any:
        if name not in self.known:
            raise UnknownToolError(name)
        return self.known[name]

    async def run_tool(self, name: str, arguments: dict[str, Any], *, extras: Any = None, door_call: Any) -> Any:
        trace = get_ambient_trace_context()
        self.runs.append(
            {
                "name": name,
                "arguments": arguments,
                "extras": dict(extras or {}),
                "identity": get_execution_identity(),
                "principal": acting_principal(),
                "attribution": get_run_attribution(),
                "context": current_state_context(),
                "trace": trace,
            }
        )
        if self.error is not None:
            raise self.error
        value = serialize_tool_result(self.result)
        await door_call.settle(DispatchScope(), None, self.result, value)
        return value


class _Interactions:
    def __init__(self, kind: str) -> None:
        self.kind = kind

    async def normalise_started(self, value: Any) -> Any:
        return SimpleNamespace(kind=self.kind, result=value)


@pytest.fixture
def tools(recording_monitoring: RecordingMonitoring, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Tools]:
    registry = _Tools({"echo": SimpleNamespace(meta={}), "durable": SimpleNamespace(meta={"tai42/crash_resume": True})})
    monitoring = SimpleNamespace(active=recording_monitoring)
    process_app = SimpleNamespace(fastmcp=None, _tool_binding=registry)
    monkeypatch.setattr("tai42_skeleton.app.instance.build_app", lambda: process_app)
    with tai42_app.bound(SimpleNamespace(tools=registry, interactions=_Interactions("result"), monitoring=monitoring)):
        yield registry


async def _capture_under_the_callers_span(
    recording_monitoring: RecordingMonitoring, kind: deferred_mod.ToolCallKind
) -> dict:
    writer = recording_monitoring.writer
    writer.active_trace_id = _TRACE
    writer.next_span_id = _CALLER_SPAN
    with writer.start_span(name="caller", kind=SpanKind.TOOL):
        payload = await kind.capture("echo", {"x": 1})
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

    monkeypatch.setattr("tai42_skeleton.authz.execution.bind_execution_identity", _bind)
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


async def test_a_call_captured_with_no_identity_fails_with_the_continuation_doors_text(
    tools: _Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_execution_gate(monkeypatch, enable=True)
    kind = deferred_mod.ToolCallKind()
    payload = await kind.capture("echo", {})
    assert payload["identity"] is None
    with pytest.raises(IdentityBindError) as refused:
        await kind.apply(payload, idempotency_key="1:0")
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


async def test_a_raising_target_leaves_the_deferred_call_span_at_error(
    tools: _Tools, recording_monitoring: RecordingMonitoring, execution_gate_off: None
) -> None:
    kind = deferred_mod.ToolCallKind()
    payload = await _capture_under_the_callers_span(recording_monitoring, kind)
    tools.error = RuntimeError("target boom")
    with pytest.raises(RuntimeError, match="target boom"):
        await kind.apply(payload, idempotency_key="1:0")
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
    payload = await kind.capture("echo", {})
    assert (payload["trace_id"], payload["parent_span_id"]) == (None, None)
    await kind.apply(payload, idempotency_key="1:0")
    assert recording_monitoring.writer.spans == []
    assert tools.runs[0]["trace"] is None


async def test_a_revoked_key_refuses_the_call_loudly(tools: _Tools, monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def _revoked(user_id: str, *, bound_fingerprint: str, door: str, owner=None):
        raise PermissionDeniedError("the key was rotated")
        yield

    monkeypatch.setattr("tai42_skeleton.authz.execution.bind_execution_identity", _revoked)
    kind = deferred_mod.ToolCallKind()
    with pytest.raises(PermissionDeniedError, match="rotated"):
        await kind.apply({"tool": "echo", "arguments": {}, "identity": ["key-1", "fp-1"]}, idempotency_key="1:0")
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
    with pytest.raises(IdentityBindError) as refused:
        await kind.apply({"tool": "echo", "arguments": {}, "identity": ["key-1", "fp-1"]}, idempotency_key="1:0")
    assert str(refused.value) == "the continuation door's identity cannot be bound: its key is disabled"
    assert tools.runs == []


async def test_a_call_captured_with_access_control_off_rebinds_as_the_deployment(
    tools: _Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_execution_gate(monkeypatch, enable=False)
    kind = deferred_mod.ToolCallKind()
    async with execution_module.bind_execution_identity(None, bound_fingerprint=None, door="api", owner=None):
        payload = await kind.capture("echo", {})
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
        await kind.apply({"tool": "echo", "arguments": {}, "identity": None}, idempotency_key="1:0")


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
        await kind.capture("nope", {})
    with pytest.raises(
        DeferredCallRefusedError, match="deferred call to 'echo' carries arguments that are not plain JSON"
    ):
        await kind.capture("echo", {"secret": SecretValue("s")})


async def test_only_a_tool_declaring_crash_resume_is_resumable(tools: _Tools) -> None:
    kind = deferred_mod.ToolCallKind()
    assert await kind.resumable({"tool": "durable"}) is True
    assert await kind.resumable({"tool": "echo"}) is False
    assert await kind.resumable({"tool": "gone"}) is False
