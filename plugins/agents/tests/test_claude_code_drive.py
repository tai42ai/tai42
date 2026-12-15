"""``claude_code`` end-to-end drives over the fake sandbox + a scripted runner stub.

These are tool-face (ephemeral, thread-less) runs: no workspace lease, no Redis. The fake
sandbox runs ``python -m tai_runner`` as a real subprocess, so the whole exec path — framing,
stdin answers, session-id capture off the init frame, usage emission — is exercised.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.agent.events import (
    MessageDelta,
    MessageFinal,
    ReasoningStep,
    StructuredFinal,
    SuspendedFinal,
    ToolCallStep,
    ToolResultStep,
)
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ResolvedConnectionAuth
from tai42_contract.conversations import ReplyTo, ReplyToStatus
from tai42_contract.interactions import AskAnswer
from tai42_contract.monitoring.models import SpanKind, TokenUsage
from tai42_contract.sandbox import SandboxSession, SandboxSessionSpec
from tai42_contract.template import TemplatedText, TemplateNotFoundError

import tai42_agents.claude_code.agent as agent_module
import tai42_agents.claude_code.live_sessions as live_sessions_module
import tai42_agents.claude_code.workspace as workspace_module
from tai42_agents.claude_code.agent import ClaudeCodeAgent
from tai42_agents.claude_code.errors import ClaudeCodeError
from tai42_agents.claude_code.inputs import SubagentSpecShape
from tai42_agents.claude_code.protocol import ProtocolError
from tai42_agents.claude_code.settings import ClaudeCodeSettings, ConnectionCred, StaticCred

from ._claude_app import LocalApp, RecordingWriter, build_local_app
from ._claude_stubs import (
    ASYNC_ASK,
    ENV_CRED_ECHO,
    EVENTS_RICH,
    FATAL,
    FORM_SYNC_ASK,
    MESSAGE,
    STRUCTURED,
    SYNC_ASK,
    TOOL_CALL,
    TOOL_CALL_UNGRANTED,
    VERSION_MISMATCH,
    payload_for,
)
from ._sandbox_fake import make_fake_sandbox

_DIGEST = "registry.example/claude@sha256:" + "c" * 64


@pytest.fixture(autouse=True)
def _clear_live_sessions() -> Iterator[None]:
    live_sessions_module.LIVE_SESSIONS.clear()
    yield
    live_sessions_module.LIVE_SESSIONS.clear()


def _settings(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> ClaudeCodeSettings:
    base: dict[str, Any] = {"session_image": _DIGEST, "api_key": SecretStr("modelkey")}
    base.update(overrides)
    settings = ClaudeCodeSettings(**base)
    monkeypatch.setattr(agent_module, "claude_code_settings", lambda: settings)
    return settings


def _run(app: LocalApp, **kwargs: Any) -> list[Any]:
    async def _collect() -> list[Any]:
        with tai42_app.bound(app):
            return [event async for event in ClaudeCodeAgent().astream(**kwargs)]

    return asyncio.run(_collect())


def test_message_drive_yields_delta_and_final(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    events = _run(build_local_app(), user_message=TemplatedText(content="hi"))
    assert any(isinstance(e, MessageDelta) and e.text == "hello world" for e in events)
    finals = [e for e in events if isinstance(e, MessageFinal)]
    assert len(finals) == 1
    assert finals[0].text == "hello world"


def test_structured_drive_yields_structured_final(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(STRUCTURED))
    events = _run(
        build_local_app(), user_message=TemplatedText(content="hi"), response_format={"title": "Ans", "type": "object"}
    )
    finals = [e for e in events if isinstance(e, StructuredFinal)]
    assert len(finals) == 1
    assert finals[0].data == {"answer": 42}


def test_sync_ask_is_answered_adapter_side(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(SYNC_ASK))
    asked: list[str] = []

    quote = ReplyTo(message_id="M-1", status=ReplyToStatus.FOUND, text="the earlier message")

    async def ask(question: str, **_: Any) -> Any:
        asked.append(question)
        return AskAnswer(answer="blue", reply_to=quote, params={"button_payload": "P1"})

    events = _run(build_local_app(ask=ask), user_message=TemplatedText(content="hi"))
    assert asked == ["color?"]
    # The runner reads the same answer object a resumed run reads: the answer, its quote, its params.
    handed = {"answer": "blue", "reply_to": quote.model_dump(mode="json"), "params": {"button_payload": "P1"}}
    assert any(isinstance(e, MessageFinal) and f"answer={handed}" in e.text for e in events)


def test_plain_sync_ask_forwards_the_form_fields_as_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain (non-form) ask forwards every new form field as ``None`` — the adapter's behavior
    is byte-for-byte today's plain question when the runner sets none of the form fields."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(SYNC_ASK))
    captured: dict[str, Any] = {}

    async def ask(question: str, **kwargs: Any) -> Any:
        captured["question"] = question
        captured.update(kwargs)
        return AskAnswer(answer="blue", reply_to=None, params=None)

    _run(build_local_app(ask=ask), user_message=TemplatedText(content="hi"))
    assert captured["answer_format"] == "text"
    assert captured["schema"] is None
    assert captured["data"] is None
    assert captured["pages"] is None
    assert captured["reaction_tool"] is None
    assert captured["reactions"] is None


def test_sync_form_ask_forwards_schema_data_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sync form ask carrying a schema/data/pages forwards each to ``ask`` and returns the
    validated form answer — the agent can emit a rich form, not only a plain question."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(FORM_SYNC_ASK))
    captured: dict[str, Any] = {}

    async def ask(question: str, **kwargs: Any) -> Any:
        captured["question"] = question
        captured.update(kwargs)
        return AskAnswer(answer={"color": "blue"}, reply_to=None, params=None)

    events = _run(build_local_app(ask=ask), user_message=TemplatedText(content="hi"))
    assert captured["question"] == "pick"
    assert captured["answer_format"] == "form"
    assert captured["schema"] == {"type": "object", "properties": {"color": {"type": "string"}}}
    assert captured["data"] == {"values": {"color": "blue"}}
    assert captured["pages"] == [{"title": "p1", "elements": [{"kind": "field", "name": "color"}]}]
    # A plain (non-reacting) form leaves the reaction fields unset.
    assert captured["reaction_tool"] is None
    assert captured["reactions"] is None
    assert any(
        isinstance(e, MessageFinal)
        and "answer={'answer': {'color': 'blue'}, 'reply_to': None, 'params': None}" in e.text
        for e in events
    )


def test_proxied_tool_call_runs_under_run_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(TOOL_CALL))
    app = build_local_app(tool_runners={"mytool": lambda **kw: {"echo": kw}})
    token = set_request_user_id("user-1")
    try:
        events = _run(app, user_message=TemplatedText(content="hi"), tool_names=["mytool"])
    finally:
        reset_request_user_id(token)
    assert any(isinstance(e, MessageDelta) and "err=False" in e.text for e in events)


def test_the_runner_payload_carries_each_granted_tools_schema_and_description(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner declares each granted tool to the model with the platform's own description and
    argument schema (read off its client-tool handle), never a placeholder."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    captured: dict[str, Any] = {}
    real = workspace_module.build_options_payload

    def _capture(**kwargs: Any) -> Any:
        captured["proxy_tools"] = kwargs["proxy_tools"]
        return real(**kwargs)

    monkeypatch.setattr(workspace_module, "build_options_payload", _capture)

    def lookup(city: str, units: str = "metric") -> dict[str, str]:
        return {"city": city, "units": units}

    app = build_local_app(tool_runners={"lookup": lookup})
    token = set_request_user_id("user-1")
    try:
        _run(app, user_message=TemplatedText(content="hi"), tool_names=["lookup"])
    finally:
        reset_request_user_id(token)
    (spec,) = captured["proxy_tools"]
    assert spec["name"] == "lookup"
    assert spec["description"] == "The lookup tool."
    assert spec["input_schema"]["properties"].keys() == {"city", "units"}
    assert spec["input_schema"]["required"] == ["city"]


def test_tool_call_outside_allowlist_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(TOOL_CALL_UNGRANTED))
    app = build_local_app(tool_runners={"granted": lambda **kw: 1})
    token = set_request_user_id("user-1")
    try:
        with pytest.raises(ProtocolError, match="outside the granted allowlist"):
            _run(app, user_message=TemplatedText(content="hi"), tool_names=["granted"])
    finally:
        reset_request_user_id(token)


def test_usage_emits_into_active_trace_via_span_update(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, model="claude-x")
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    writer = RecordingWriter()
    _run(build_local_app(writer=writer), user_message=TemplatedText(content="hi"))
    assert len(writer.spans) == 1
    span = writer.spans[0]
    assert span["kind"] == SpanKind.LLM
    assert span["model"] == "claude-x"
    assert span["usage"] == TokenUsage(input_tokens=3, output_tokens=5)
    # The cost half must NOT route through update_current_span (which carries no cost).
    assert writer.update_current_calls == []


def test_standalone_run_opens_the_usage_span_as_the_root_of_its_own_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    # A standalone run has no lineage, so the usage span opens with no trace context and the
    # writer roots a new trace on it rather than dropping it: the model calls happen in the
    # sandbox and bypass the platform LLM seam, so this is the only record of the run's usage.
    _settings(monkeypatch, model="claude-x")
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    writer = RecordingWriter()  # trace_id stays None: no active trace, no ambient carrier
    _run(build_local_app(writer=writer), user_message=TemplatedText(content="hi"))
    assert len(writer.spans) == 1
    span = writer.spans[0]
    assert span["kind"] == SpanKind.LLM
    assert span["usage"] == TokenUsage(input_tokens=3, output_tokens=5)
    assert span["trace_context"] is None


def test_usage_span_joins_the_ambient_trace_when_driven_as_a_node(monkeypatch: pytest.MonkeyPatch) -> None:
    # Driven as a node under a monitored driver, the run JOINS the driver's trace: the
    # ambient deposit resolves the lineage, so the usage span nests under the SAME trace.
    from tai42_contract.monitoring import TraceContext, ambient_trace_context

    _settings(monkeypatch, model="claude-x")
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    writer = RecordingWriter()
    with ambient_trace_context(TraceContext(trace_id="driver-trace", parent_span_id="driver-span")):
        _run(build_local_app(writer=writer), user_message=TemplatedText(content="hi"))
    assert len(writer.spans) == 1
    ctx = writer.spans[0]["trace_context"]
    assert ctx.trace_id == "driver-trace"
    assert ctx.parent_span_id == "driver-span"


def test_async_ask_on_ephemeral_run_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(ASYNC_ASK))
    events = _run(build_local_app(), user_message=TemplatedText(content="hi"))
    # No park on a thread-less run; the model got a tool error instead.
    assert not any(isinstance(e, SuspendedFinal) for e in events)
    assert any(isinstance(e, MessageDelta) and "refused=True" in e.text for e in events)


def test_ephemeral_run_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    # The cache keys weak references and the run destroys its ephemeral session, so the test holds every
    # session the sandbox creates: a wrongly cached entry then stays in the cache for the assertion to see.
    sandbox = make_fake_sandbox()
    created: list[SandboxSession] = []
    create_session = sandbox.create_session

    async def _create_and_hold(spec: SandboxSessionSpec) -> SandboxSession:
        session = await create_session(spec)
        created.append(session)
        return session

    monkeypatch.setattr(sandbox, "create_session", _create_and_hold)
    _run(build_local_app(sandbox=sandbox), user_message=TemplatedText(content="hi"))
    assert len(created) == 1
    assert live_sessions_module.LIVE_SESSIONS == {}


def test_sdk_version_mismatch_is_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(VERSION_MISMATCH))
    with pytest.raises(ProtocolError, match="version"):
        _run(build_local_app(), user_message=TemplatedText(content="hi"))


def test_tool_names_without_identity_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    with pytest.raises(ClaudeCodeError, match="no bound execution identity"):
        _run(build_local_app(), user_message=TemplatedText(content="hi"), tool_names=["t"])


def test_fatal_frame_raises_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner ``fatal`` up-frame is a loud protocol error, never a silent terminal."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(FATAL))
    with pytest.raises(ProtocolError, match="fatal error"):
        _run(build_local_app(), user_message=TemplatedText(content="hi"))


def test_proxied_tool_exception_round_trips_as_error_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxied tool that RAISES is returned to the runner as an ``is_error`` result frame
    carrying the exception text — never swallowed, never crashing the drive."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(TOOL_CALL))

    def boom(**_kw: Any) -> Any:
        raise RuntimeError("tool boom")

    app = build_local_app(tool_runners={"mytool": boom})
    token = set_request_user_id("user-1")
    try:
        events = _run(app, user_message=TemplatedText(content="hi"), tool_names=["mytool"])
    finally:
        reset_request_user_id(token)
    # The stub echoed the result frame back: the error flag is set and the exception text carried.
    assert any(isinstance(e, MessageDelta) and "err=True" in e.text and "tool boom" in e.text for e in events)


def test_non_text_events_map_to_contract_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner's ``thinking`` / ``tool_use`` / ``tool_result`` events map to
    ReasoningStep / ToolCallStep / ToolResultStep; a blank ``thinking`` is dropped."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(EVENTS_RICH))
    events = _run(build_local_app(), user_message=TemplatedText(content="hi"))
    reasoning = [e for e in events if isinstance(e, ReasoningStep)]
    assert [e.text for e in reasoning] == ["pondering"]  # the whitespace-only thinking is skipped
    calls = [e for e in events if isinstance(e, ToolCallStep)]
    assert len(calls) == 1
    assert calls[0].tool == "grep"
    assert calls[0].args == {"q": "x"}
    assert calls[0].call_id == "u1"
    results = [e for e in events if isinstance(e, ToolResultStep)]
    assert len(results) == 1
    assert results[0].call_id == "u1"
    assert results[0].result == "hit"
    assert results[0].is_error is False


def test_subagent_system_prompt_renders_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """A subagent's by-id system prompt resolves through the resource manager and the RENDERED
    text is what reaches the options payload the runner receives."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    captured: dict[str, Any] = {}
    real = workspace_module.build_options_payload

    def _capture(**kwargs: Any) -> Any:
        captured["subagents"] = kwargs["subagents"]
        return real(**kwargs)

    monkeypatch.setattr(workspace_module, "build_options_payload", _capture)
    app = build_local_app(templates={"sp-id": "stored instructions"})
    _run(
        app,
        user_message=TemplatedText(content="hi"),
        subagents=[SubagentSpecShape(name="reviewer", system_prompt=TemplatedText(id="sp-id"))],
    )
    assert captured["subagents"][0]["system_prompt"] == "stored instructions"


def test_subagent_system_prompt_missing_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A subagent's by-id system prompt whose resource is absent fails loudly at the point of
    use, never rendering as empty text."""
    _settings(monkeypatch)
    app = build_local_app()
    with pytest.raises(TemplateNotFoundError, match="'absent'"):
        _run(
            app,
            user_message=TemplatedText(content="hi"),
            subagents=[SubagentSpecShape(name="reviewer", system_prompt=TemplatedText(id="absent"))],
        )


def test_static_and_env_connection_creds_reach_the_clean_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Credential passthrough: a STATIC cred bakes its value under ``env_name`` in the CLEAN
    session env, and a connection cred with ``delivery="env"`` bakes its RESOLVED value under
    ``env_name`` too — both distinct from the per-turn bearer FILE path. A regression here would
    silently drop an operator's service cred, so assert both land in the runner's ``os.environ``."""
    _settings(
        monkeypatch,
        creds=[
            StaticCred(env_name="SERVICE_TOKEN", value=SecretStr("static-secret")),
            ConnectionCred(
                env_name="CONN_KEY",
                connection_id="conn-1",
                provider_id="svc",
                sub_service="api",
                delivery="env",
            ),
        ],
    )
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(ENV_CRED_ECHO))
    app = build_local_app(resolver=lambda *_a: ResolvedConnectionAuth(access_token=SecretStr("resolved-env-val")))
    events = _run(app, user_message=TemplatedText(content="hi"))
    finals = [e for e in events if isinstance(e, MessageFinal)]
    assert len(finals) == 1
    assert finals[0].text == "static=static-secret,conn=resolved-env-val"
