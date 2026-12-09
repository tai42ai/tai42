"""``claude_code`` threaded drives: the cross-worker workspace lease, SDK session capture +
resume, per-turn bearer refresh, the terminal credential scrub (vs park survival), and the
async park. The park index + lease are routed at an in-memory fakeredis.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakeredis import aioredis
from pydantic import SecretStr
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.agent.events import MessageDelta, MessageFinal, SuspendedFinal
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ResolvedConnectionAuth
from tai42_contract.interactions import (
    ChainedResume,
    DeliveryAddress,
    RunTerminalFailed,
    SuspendedInteraction,
    get_chained_resume,
    get_park_completion,
    get_resume_continuation_tool,
    reset_park_completion,
    set_park_completion,
)
from tai42_contract.sandbox import ExecResult, SandboxError, SandboxPolicy
from tai42_contract.template import TemplatedText
from tai42_kit.interactions.park_index import superstep_id as compute_superstep_id

import tai42_agents._internal.park.lease as lease_mod
import tai42_agents.claude_code.agent as agent_module
import tai42_agents.claude_code.live_sessions as live_sessions_module
import tai42_agents.claude_code.workspace as workspace_module
from tai42_agents._internal.park import agent_resume, workspace_lease
from tai42_agents._internal.park.errors import WorkspaceLeaseHeldError
from tai42_agents._internal.park.park_binding import agents_park_index
from tai42_agents._internal.sandbox_util import workspace_key_for
from tai42_agents._internal.session_cred import SessionCredError
from tai42_agents.claude_code.agent import ClaudeCodeAgent
from tai42_agents.claude_code.errors import ClaudeCodeError
from tai42_agents.claude_code.protocol import ProtocolError
from tai42_agents.claude_code.session_records import read_session_id
from tai42_agents.claude_code.settings import ClaudeCodeSettings, ConnectionCred

from ._claude_app import LocalApp, build_local_app
from ._claude_stubs import (
    ASYNC_ASK,
    CRED_ECHO,
    FORM_ASYNC_REACTING_ASK,
    MESSAGE,
    MESSAGE_SESSION_OTHER,
    QUERY_ECHO,
    REDACT_TRANSCRIPT,
    RESUME_ID_ECHO,
    RESUME_ONCE,
    RESUME_REDRIVE,
    TOOL_CALL,
    TOOL_CALL_PARK,
    payload_for,
)
from ._sandbox_fake import FakeSandboxSession, make_fake_sandbox
from .conftest import bind_park_index

# A minimal resume options snapshot (the shape ``astream`` stores on the park identity's
# ``rebuild_kwargs`` and ``aresume_park`` rebuilds the turn from).
_RESUME_SNAPSHOT: dict[str, Any] = {
    "user_message": "",
    "system_message": "",
    "tool_names": [],
    "skills": [],
    "inline_skills": [],
    "response_format": None,
    "max_turns": None,
    "subagents": [],
}


def _scrub_on_policy() -> SandboxPolicy:
    """The permissive geometry with the platform transcript-scrub knob turned ON."""
    return SandboxPolicy(egress="egress", isolation="none", scrub_transcript=True, durable=True)


_DIGEST = "registry.example/claude@sha256:" + "d" * 64
_CREDS_PATH = ".claude-home/.creds/GH_TOKEN"


@pytest.fixture(autouse=True)
def _clear_live_sessions() -> Iterator[None]:
    live_sessions_module.LIVE_SESSIONS.clear()
    yield
    live_sessions_module.LIVE_SESSIONS.clear()


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> aioredis.FakeRedis:
    """Route BOTH the park index and the workspace lease at one in-memory fakeredis."""
    redis = aioredis.FakeRedis(decode_responses=True)

    @contextlib.asynccontextmanager
    async def _client() -> AsyncIterator[Any]:
        yield redis

    bind_park_index(monkeypatch, redis)
    monkeypatch.setattr(lease_mod, "_lease_client", _client)
    return redis


def _settings(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> ClaudeCodeSettings:
    base: dict[str, Any] = {"session_image": _DIGEST, "api_key": SecretStr("modelkey")}
    base.update(overrides)
    settings = ClaudeCodeSettings(**base)
    monkeypatch.setattr(agent_module, "claude_code_settings", lambda: settings)
    return settings


async def _astream(app: LocalApp, **kwargs: Any) -> list[Any]:
    with tai42_app.bound(app):
        return [event async for event in ClaudeCodeAgent().astream(**kwargs)]


def _run(app: LocalApp, **kwargs: Any) -> list[Any]:
    return asyncio.run(_astream(app, **kwargs))


async def _parking_ask(_question: str, *, expiry_at: datetime | None = None, **_: Any) -> Any:
    """An async ask that parks as ``int-1``, stamped with the resume owner the threaded drive bound."""
    return SuspendedInteraction(
        interaction_id="int-1",
        expiry_at=expiry_at or datetime.now(UTC) + timedelta(hours=1),
        resume_owner=get_resume_continuation_tool(),
    )


async def _park_turn(monkeypatch: pytest.MonkeyPatch, thread_id: str) -> None:
    """A threaded turn that parks on ``int-1``, leaving the SDK session id a resume continues from."""
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(ASYNC_ASK))
    _ = [e async for e in ClaudeCodeAgent().astream(user_message=TemplatedText(content="go"), thread_id=thread_id)]


def _bearer_cred() -> ConnectionCred:
    return ConnectionCred(env_name="GH_TOKEN", connection_id="conn-1", provider_id="github", sub_service="api")


@pytest.mark.usefixtures("fake_redis")
def test_threaded_turn_captures_and_persists_the_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    app = build_local_app()  # its sandbox holds the session the cache entry points at
    events = _run(app, user_message=TemplatedText(content="hi"), thread_id="t1")
    assert any(isinstance(e, MessageFinal) for e in events)
    session = live_sessions_module.LIVE_SESSIONS[workspace_key_for("claude_code", "t1")]
    raw = asyncio.run(session.get_file(".runner/session_id"))
    assert b"sess-1" in raw


@pytest.mark.usefixtures("fake_redis")
def test_second_threaded_turn_reuses_and_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    app = build_local_app()
    key = workspace_key_for("claude_code", "t1")

    async def _two_turns() -> list[Any]:
        await _astream(app, user_message=TemplatedText(content="turn1"), thread_id="t1")
        first = live_sessions_module.LIVE_SESSIONS[key]
        events = await _astream(app, user_message=TemplatedText(content="turn2"), thread_id="t1")
        # Turn 2 reuses the same live session (its create-time spec.env intact) and resumes the
        # persisted SDK id — the MESSAGE stub reports the same id, so no mismatch is raised.
        assert live_sessions_module.LIVE_SESSIONS[key] is first
        return events

    events = asyncio.run(_two_turns())
    assert any(isinstance(e, MessageFinal) for e in events)


@pytest.mark.usefixtures("fake_redis")
def test_a_turn_after_the_sandbox_reaped_the_cached_session_starts_a_new_one(monkeypatch: pytest.MonkeyPatch) -> None:
    # A threaded session idle past its ttl (a park waiting on its answer) is reaped by the sandbox while this
    # worker still caches it; the next turn opens a new session over the kept workspace and resumes the SDK session.
    _settings(monkeypatch, session_ttl_seconds=60)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    sandbox = make_fake_sandbox()
    app = build_local_app(sandbox=sandbox)
    key = workspace_key_for("claude_code", "t1")

    async def _turn_reap_turn() -> tuple[Any, Any, list[Any]]:
        await _astream(app, user_message=TemplatedText(content="turn1"), thread_id="t1")
        first = live_sessions_module.LIVE_SESSIONS[key]
        later = datetime.now(UTC) + timedelta(seconds=120)
        monkeypatch.setattr(sandbox, "_now", lambda: later)
        assert await sandbox.reap() == [first.id]
        # Turn 2's runner reports a fresh SDK id unless it is asked to resume one, so only a kept workspace
        # (holding turn 1's stored id) makes it resume sess-1.
        monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(RESUME_ID_ECHO))
        events = await _astream(app, user_message=TemplatedText(content="turn2"), thread_id="t1")
        return first, live_sessions_module.LIVE_SESSIONS[key], events

    first, second, events = asyncio.run(_turn_reap_turn())
    assert second is not first
    assert any(isinstance(e, MessageFinal) and e.text == "resumed=sess-1" for e in events)
    assert asyncio.run(read_session_id(second)) == "sess-1"


@pytest.mark.usefixtures("fake_redis")
def test_bearer_file_refreshes_across_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, creds=[_bearer_cred()])
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(CRED_ECHO))
    tokens = iter(["tok1", "tok2"])

    def resolver(*_a: str) -> ResolvedConnectionAuth:
        return ResolvedConnectionAuth(access_token=SecretStr(next(tokens)))

    app = build_local_app(resolver=resolver)

    async def _two_turns() -> tuple[list[Any], list[Any]]:
        return (
            await _astream(app, user_message=TemplatedText(content="t1"), thread_id="t1"),
            await _astream(app, user_message=TemplatedText(content="t2"), thread_id="t1"),
        )

    token = set_request_user_id("user-1")
    try:
        first, second = asyncio.run(_two_turns())
    finally:
        reset_request_user_id(token)
    assert any(isinstance(e, MessageFinal) and "tok1" in e.text for e in first)
    # Turn 2 RE-WROTE the bearer file on the reused session — the refreshed token reached it.
    assert any(isinstance(e, MessageFinal) and "tok2" in e.text for e in second)


@pytest.mark.usefixtures("fake_redis")
def test_terminal_exit_scrubs_the_bearer_file(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, creds=[_bearer_cred()])
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    app = build_local_app(resolver=lambda *_a: ResolvedConnectionAuth(access_token=SecretStr("tok1")))
    token = set_request_user_id("user-1")
    try:
        _run(app, user_message=TemplatedText(content="hi"), thread_id="t1")
    finally:
        reset_request_user_id(token)
    session = live_sessions_module.LIVE_SESSIONS[workspace_key_for("claude_code", "t1")]
    with pytest.raises(SandboxError):
        asyncio.run(session.get_file(_CREDS_PATH))


@pytest.mark.usefixtures("fake_redis")
def test_required_connection_cred_resolving_to_nothing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, creds=[_bearer_cred()])
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    app = build_local_app(resolver=lambda *_a: None)
    token = set_request_user_id("user-1")
    try:
        with pytest.raises(SessionCredError, match="resolved to no usable credential for the current caller"):
            _run(app, user_message=TemplatedText(content="hi"), thread_id="t1")
    finally:
        reset_request_user_id(token)


@pytest.mark.usefixtures("fake_redis")
def test_held_lease_busy_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    app = build_local_app()

    async def _drive_while_held() -> None:
        key = workspace_key_for("claude_code", "t1")
        async with workspace_lease(key, lease_ms=60_000):
            with tai42_app.bound(app):
                async for _ in ClaudeCodeAgent().astream(user_message=TemplatedText(content="hi"), thread_id="t1"):
                    pass

    with pytest.raises(WorkspaceLeaseHeldError):
        asyncio.run(_drive_while_held())


@pytest.mark.usefixtures("fake_redis")
def test_proxied_tool_that_parks_suspends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # A proxied tool that async-parks returns the generic SuspendedInteraction sentinel;
    # _on_tool_call recognizes it by TYPE and drives the SAME park tail the agent's own ask
    # takes — persist the durable index, stop the runner, surface one SuspendedFinal.
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(TOOL_CALL_PARK))
    deadline = datetime.now(UTC) + timedelta(minutes=5)

    def parking_tool(**_kwargs: Any) -> SuspendedInteraction:
        # Faithful to ``ask(mode="async")``: the park it mints names the resume
        # continuation bound around this drive as its owner, so the drive may adopt it.
        return SuspendedInteraction(
            interaction_id="i-tool", expiry_at=deadline, resume_owner=get_resume_continuation_tool()
        )

    app = build_local_app(tool_runners={"parkingtool": parking_tool})

    async def _park_then_read() -> tuple[list[Any], Any]:
        # The astream drive and the index read share ONE event loop (the fakeredis client is
        # loop-bound), so the persisted entry is read back on the same loop it was written on.
        events = await _astream(
            app, user_message=TemplatedText(content="deploy it"), thread_id="t1", tool_names=["parkingtool"]
        )
        return events, await agents_park_index().read_entry("i-tool")

    token = set_request_user_id("user-1")
    try:
        events, entry = asyncio.run(_park_then_read())
    finally:
        reset_request_user_id(token)
    suspended = [e for e in events if isinstance(e, SuspendedFinal)]
    assert len(suspended) == 1
    assert suspended[0].interaction_ids == ["i-tool"]
    assert suspended[0].thread_id == "t1"
    # The park is recorded into the durable index, resumable by the tool's interaction id.
    assert entry is not None
    assert entry["agent_name"] == "claude_code"
    assert entry["thread_id"] == "t1"


@pytest.mark.usefixtures("fake_redis")
def test_proxied_tool_dispatch_is_delivery_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    # A parking driver reached through a proxied tool captures the cross-driver CHAIN routing
    # (``chained_resume``) so it re-enters this agent at its terminal, while the door's out-of-band
    # address flows DOWN unchanged (the platform delivers it — no driver fires the door completion,
    # so there is no hijack to guard). The door binding is restored around the dispatch.
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(TOOL_CALL))
    bound = DeliveryAddress(tool="conversation_deliver", context=None, thread_id="bridge:acme:alice")
    chain_seen: list[ChainedResume | None] = []
    door_seen: list[DeliveryAddress] = []

    def peeking_tool(**_kwargs: Any) -> str:
        chain_seen.append(get_chained_resume())
        door_seen.append(get_park_completion())
        return "peeked"

    app = build_local_app(tool_runners={"peektool": peeking_tool})

    completion_token = set_park_completion(bound.tool, thread_id=bound.thread_id)
    # A proxied tool call needs a bound execution identity (the door's entitlement gate).
    user_token = set_request_user_id("user-1")
    try:
        _run(app, user_message=TemplatedText(content="deploy it"), thread_id="t1", tool_names=["peektool"])
        assert get_park_completion() == bound
    finally:
        reset_request_user_id(user_token)
        reset_park_completion(completion_token)

    # The proxied dispatch leaked NO chain of an outer dispatch (``chained_resume`` cleared to
    # None), and the door's out-of-band address flowed down to it unchanged — the platform, not the
    # nested driver, delivers the agent's own answer there.
    assert chain_seen == [None]
    assert door_seen == [bound]


@pytest.mark.usefixtures("fake_redis")
def test_proxied_tool_park_this_session_does_not_own_is_refused_to_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A proxied tool that drove a NESTED run which parked hands back a park resumed on that
    # run's own path — ``agent_resume`` is never fired for this session. Parking on it would
    # suspend the session forever, so it is refused to the MODEL as a tool error (the same
    # door the thread-less refusal takes) and the turn runs on to its own terminal, with
    # nothing of this session's parked.
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(TOOL_CALL))

    def nested_driver_tool(**_kwargs: Any) -> SuspendedInteraction:
        return SuspendedInteraction(interaction_id="i-nested", resume_owner="nested_driver_resume")

    app = build_local_app(tool_runners={"parkingtool": nested_driver_tool})

    async def _drive() -> tuple[list[Any], Any]:
        events = await _astream(
            app, user_message=TemplatedText(content="deploy it"), thread_id="t1", tool_names=["parkingtool"]
        )
        return events, await agents_park_index().read_entry("i-nested")

    token = set_request_user_id("user-1")
    try:
        events, entry = asyncio.run(_drive())
    finally:
        reset_request_user_id(token)
    assert not [e for e in events if isinstance(e, SuspendedFinal)]
    # The stub echoes the result frame back: the error flag is set and the refusal explains the
    # park was raised under a different run's resume binding — without naming either owner (the
    # bound continuation is a public name and echoing it would hand a model the claim string).
    echoed = [e for e in events if isinstance(e, MessageDelta) and "err=True" in e.text]
    assert len(echoed) == 1
    assert "different run's resume binding" in echoed[0].text
    assert "'nested_driver_resume'" not in echoed[0].text
    assert "agent_resume" not in echoed[0].text
    assert entry is None


@pytest.mark.usefixtures("fake_redis")
def test_async_ask_on_threaded_run_parks(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, creds=[_bearer_cred()])
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(ASYNC_ASK))

    async def ask(_question: str, *, expiry_at: datetime | None = None, **_: Any) -> Any:
        # Stamp the resume owner the real platform ask does — the continuation bound by the
        # threaded drive — so the sentinel is faithful to what the ask actually mints.
        return SuspendedInteraction(
            interaction_id="int-1",
            expiry_at=expiry_at or datetime.now(UTC),
            resume_owner=get_resume_continuation_tool(),
        )

    app = build_local_app(ask=ask, resolver=lambda *_a: ResolvedConnectionAuth(access_token=SecretStr("tok1")))
    token = set_request_user_id("user-1")
    try:
        events = _run(app, user_message=TemplatedText(content="deploy it"), thread_id="t1")
    finally:
        reset_request_user_id(token)
    suspended = [e for e in events if isinstance(e, SuspendedFinal)]
    assert len(suspended) == 1
    assert suspended[0].interaction_ids == ["int-1"]
    assert suspended[0].thread_id == "t1"
    # A park-suspend exit does NOT scrub the bearer file — it survives for the expiry resume.
    session = live_sessions_module.LIVE_SESSIONS[workspace_key_for("claude_code", "t1")]
    assert asyncio.run(session.get_file(_CREDS_PATH))  # present, no SandboxError


@pytest.mark.usefixtures("fake_redis")
def test_async_reacting_form_ask_forwards_schema_data_pages_and_reaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """A threaded async ask for a REACTING form forwards the schema/data/pages AND the
    reaction_tool/reactions to ``ask``, and parks — the agent can emit a reacting form."""
    _settings(monkeypatch, creds=[_bearer_cred()])
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(FORM_ASYNC_REACTING_ASK))
    captured: dict[str, Any] = {}

    async def ask(question: str, *, expiry_at: datetime | None = None, **kwargs: Any) -> Any:
        captured["question"] = question
        captured.update(kwargs)
        return SuspendedInteraction(
            interaction_id="int-form",
            expiry_at=expiry_at or datetime.now(UTC),
            resume_owner=get_resume_continuation_tool(),
        )

    app = build_local_app(ask=ask, resolver=lambda *_a: ResolvedConnectionAuth(access_token=SecretStr("tok1")))
    token = set_request_user_id("user-1")
    try:
        events = _run(app, user_message=TemplatedText(content="deploy it"), thread_id="t1")
    finally:
        reset_request_user_id(token)
    assert captured["answer_format"] == "form"
    assert captured["schema"] == {"type": "object", "properties": {"color": {"type": "string"}}}
    assert captured["data"] == {"values": {}}
    assert captured["pages"] == [{"title": "p1", "elements": [{"kind": "field", "name": "color"}]}]
    assert captured["reaction_tool"] == "recolor"
    assert captured["reactions"] == {"field_changed": ["color"], "submitted": True}
    suspended = [e for e in events if isinstance(e, SuspendedFinal)]
    assert len(suspended) == 1
    assert suspended[0].interaction_ids == ["int-form"]


@pytest.mark.usefixtures("fake_redis")
def test_real_async_ask_parks_then_agent_resume_drives_to_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    # END-TO-END: a REAL async ask — one that ENFORCES the resume-continuation contract, NOT a
    # stub that unconditionally returns a sentinel — parks ONLY because the threaded drive now
    # binds the resume continuation; ``agent_resume`` then rebuilds the parked turn and drives it
    # to a clean terminal. Without the drive's continuation binding the ask would refuse loudly
    # ("async ask requires a resuming driver") and no park would ever be produced.
    _settings(monkeypatch, creds=[_bearer_cred()])
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(ASYNC_ASK))
    deadline = datetime.now(UTC) + timedelta(hours=1)

    async def real_ask(_question: str, *, expiry_at: datetime | None = None, mode: str = "sync", **_: Any) -> Any:
        # Mirror the platform helper's async guard: an async ask REQUIRES a resuming driver bound
        # in the resume-continuation context, else it refuses loudly and produces no park.
        assert mode == "async"
        if get_resume_continuation_tool() is None:
            raise RuntimeError("async ask requires a resuming driver (no resume_continuation_tool is bound)")
        # Stamp the bound continuation as the resume owner, exactly as the platform helper does.
        return SuspendedInteraction(
            interaction_id="int-e2e", expiry_at=expiry_at or deadline, resume_owner=get_resume_continuation_tool()
        )

    agent = ClaudeCodeAgent()
    app = build_local_app(
        ask=real_ask,
        resolver=lambda *_a: ResolvedConnectionAuth(access_token=SecretStr("tok1")),
        agents={"claude_code": agent},
    )

    async def _park_then_resume() -> tuple[list[Any], Any, Any]:
        with tai42_app.bound(app):
            events = [
                event
                async for event in agent.astream(user_message=TemplatedText(content="deploy it"), thread_id="te2e")
            ]
            # The REAL async ask actually parked: the interaction is durable and resumable.
            assert await agents_park_index().read_entry("int-e2e") is not None
            # Resume drives a fresh session to a clean terminal (swap in the resume stub).
            monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(RESUME_ONCE))
            result = await agent_resume("int-e2e", "yes ship it")
            entry = await agents_park_index().read_entry("int-e2e")
            return events, result, entry

    token = set_request_user_id("user-1")
    try:
        events, result, entry = asyncio.run(_park_then_resume())
    finally:
        reset_request_user_id(token)

    suspended = [e for e in events if isinstance(e, SuspendedFinal)]
    assert len(suspended) == 1
    assert suspended[0].interaction_ids == ["int-e2e"]
    # agent_resume rebuilt the parked turn and drove it to the clean terminal.
    assert result == "done-once"
    # The clean drive tombstoned the park entry (resolved, not absent), so a lapped redelivery
    # clears benignly instead of storming on a vanished key.
    assert entry is not None
    assert _is_resolved(entry)


@pytest.mark.usefixtures("fake_redis")
def test_the_answer_reaches_the_resumed_sdk_query(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    agent = ClaudeCodeAgent()
    app = build_local_app(ask=_parking_ask, agents={"claude_code": agent})

    async def _park_then_resume() -> Any:
        with tai42_app.bound(app):
            await _park_turn(monkeypatch, "tq")
            monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(QUERY_ECHO))
            return await agent_resume("int-1", {"choice": "ship it"})

    queried = asyncio.run(_park_then_resume())

    assert '{"choice": "ship it"}' in queried


@pytest.mark.usefixtures("fake_redis")
def test_several_answers_reach_the_resumed_sdk_query_as_one_json_list(monkeypatch: pytest.MonkeyPatch) -> None:
    # A super-step that parked on two calls resumes with both answers in one user message.
    _settings(monkeypatch)
    app = build_local_app(ask=_parking_ask)
    rebuild = {"thread_id": "tm", "options_snapshot": _RESUME_SNAPSHOT}
    resume_map = {"int-1": {"int-1": "yes"}, "int-2": {"int-2": {"n": 2}}}

    async def _park_then_resume() -> Any:
        with tai42_app.bound(app):
            await _park_turn(monkeypatch, "tm")
            monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(QUERY_ECHO))
            return await ClaudeCodeAgent().aresume_park(rebuild_kwargs=rebuild, thread_id="tm", resume_map=resume_map)

    queried = asyncio.run(_park_then_resume())

    assert queried.endswith('as a JSON list: ["yes", {"n": 2}]')


@pytest.mark.usefixtures("fake_redis")
def test_resume_after_the_workspace_was_destroyed_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    # The parked thread's session is torn down WITH its workspace: the SDK session id the resume must continue is
    # gone, so the resume refuses loudly instead of starting a new SDK session that never saw the conversation.
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(ASYNC_ASK))
    sandbox = make_fake_sandbox()

    async def ask(_question: str, *, expiry_at: datetime | None = None, **_: Any) -> Any:
        return SuspendedInteraction(
            interaction_id="int-gone",
            expiry_at=expiry_at or datetime.now(UTC) + timedelta(hours=1),
            resume_owner=get_resume_continuation_tool(),
        )

    agent = ClaudeCodeAgent()
    app = build_local_app(sandbox=sandbox, ask=ask, agents={"claude_code": agent})

    async def _park_destroy_resume() -> None:
        with tai42_app.bound(app):
            _ = [e async for e in agent.astream(user_message=TemplatedText(content="deploy"), thread_id="tgone")]
            await sandbox.destroy_session(
                live_sessions_module.LIVE_SESSIONS[workspace_key_for("claude_code", "tgone")].id
            )
            monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(RESUME_ONCE))
            await agent_resume("int-gone", "yes")

    with pytest.raises(RunTerminalFailed) as failed:
        asyncio.run(_park_destroy_resume())
    assert "its workspace holds no stored SDK session id" in str(failed.value.outcome)


@pytest.mark.usefixtures("fake_redis")
def test_park_persists_a_resumable_index_entry(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(ASYNC_ASK))

    async def ask(_question: str, *, expiry_at: datetime | None = None, **_: Any) -> Any:
        deadline = expiry_at or datetime.now(UTC) + timedelta(hours=1)
        # Faithful to the platform ask: stamp the resume owner the threaded drive bound.
        return SuspendedInteraction(
            interaction_id="int-9", expiry_at=deadline, resume_owner=get_resume_continuation_tool()
        )

    async def _park_then_read() -> Any:
        await _astream(build_local_app(ask=ask), user_message=TemplatedText(content="deploy"), thread_id="t9")
        return await agents_park_index().read_entry("int-9")

    entry = asyncio.run(_park_then_read())
    assert entry is not None
    assert entry["agent_name"] == "claude_code"
    assert entry["thread_id"] == "t9"


# ---- crash-after-terminal idempotence record ----------------------------------------


@pytest.mark.usefixtures("fake_redis")
def test_resume_terminal_record_dedups_a_redelivery(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resumed super-step that reaches a clean terminal writes a durable
    ``.runner/terminal/<superstep_id>.json`` record; a redelivered resume (the winner crashed
    between the terminal and the index finalize) reads that record and re-produces the SAME
    output WITHOUT re-driving the SDK session — proven by swapping in a stub that would return a
    DIFFERENT terminal if it ran, and asserting the recorded output is returned instead."""
    _settings(monkeypatch)
    app = build_local_app(ask=_parking_ask)
    rebuild = {"thread_id": "tr", "options_snapshot": _RESUME_SNAPSHOT}
    resume_map = {"int-1": {"int-1": "yes"}}

    async def _drive_twice() -> tuple[Any, Any]:
        agent = ClaudeCodeAgent()
        with tai42_app.bound(app):
            await _park_turn(monkeypatch, "tr")
            monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(RESUME_ONCE))
            first = await agent.aresume_park(rebuild_kwargs=rebuild, thread_id="tr", resume_map=resume_map)
            # Redelivery: a stub that WOULD terminate with a different value if the SDK re-drove.
            monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(RESUME_REDRIVE))
            second = await agent.aresume_park(rebuild_kwargs=rebuild, thread_id="tr", resume_map=resume_map)
        return first, second

    first, second = asyncio.run(_drive_twice())
    assert first == "done-once"
    # The redelivery returned the RECORDED output, not the "re-driven" value the swapped stub emits.
    assert second == "done-once"
    # The durable record sits at the super-step path derived from the resumed interaction ids.
    session = live_sessions_module.LIVE_SESSIONS[workspace_key_for("claude_code", "tr")]
    superstep_id = compute_superstep_id(["int-1"])
    raw = asyncio.run(session.get_file(f".runner/terminal/{superstep_id}.json"))
    assert b"done-once" in raw


# ---- transcript-content redaction ----------------------------------------------


@pytest.mark.usefixtures("fake_redis")
def test_transcript_content_is_redacted_when_scrub_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the platform ``scrub_transcript`` knob ON, a terminal exit rewrites the KEPT
    transcript so every injected-credential VALUE (here the model credential) is replaced by the
    fixed marker — the transcript FILE survives (resume needs it), only its secret strings go."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(REDACT_TRANSCRIPT))
    app = build_local_app(policy=_scrub_on_policy())
    _run(app, user_message=TemplatedText(content="hi"), thread_id="tscrub")

    session = live_sessions_module.LIVE_SESSIONS[workspace_key_for("claude_code", "tscrub")]
    body = asyncio.run(session.get_file(".claude-home/transcript.jsonl")).decode("utf-8")
    assert "modelkey" not in body
    assert "[REDACTED]" in body


@pytest.mark.usefixtures("fake_redis")
def test_transcript_redaction_failure_raises_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transcript-redaction pass that cannot rewrite the transcript raises LOUDLY (never a
    silent leave-behind of secret material) — the same loudness as the credential-file scrub."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(REDACT_TRANSCRIPT))
    app = build_local_app(policy=_scrub_on_policy())

    original_exec = FakeSandboxSession.exec

    async def _failing_exec(self: FakeSandboxSession, argv: Any, **kwargs: Any) -> ExecResult:
        # Fail ONLY the redaction pass (its inlined script carries the marker); every other exec
        # (the credential scrub, materialize commands) runs normally.
        if list(argv[:2]) == ["python", "-c"] and "[REDACTED]" in argv[2]:
            return ExecResult(exit_code=1, stdout="", stderr="redaction blew up")
        return await original_exec(self, argv, **kwargs)

    monkeypatch.setattr(FakeSandboxSession, "exec", _failing_exec)
    with pytest.raises(ClaudeCodeError, match="transcript redaction failed"):
        _run(app, user_message=TemplatedText(content="hi"), thread_id="tfail")


# ---- resume session-id gate + malformed persisted session id ------------------------


@pytest.mark.usefixtures("fake_redis")
def test_resume_session_id_mismatch_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second threaded turn resumes the persisted SDK session id; a hello reporting a DIFFERENT
    id is a loud protocol error, never a silent drive of the wrong session (agent.py ~547)."""
    _settings(monkeypatch)
    app = build_local_app()

    async def _two_turns() -> None:
        monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
        await _astream(app, user_message=TemplatedText(content="turn1"), thread_id="t1")  # persists sess-1
        # Turn 2 reports sess-2 in its hello — mismatched against the resumed sess-1.
        monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE_SESSION_OTHER))
        await _astream(app, user_message=TemplatedText(content="turn2"), thread_id="t1")

    with pytest.raises(ProtocolError, match="resumed id"):
        asyncio.run(_two_turns())


@pytest.mark.usefixtures("fake_redis")
@pytest.mark.parametrize("corrupt", [b"not-json-at-all", b'{"session_id": ""}', b'{"other": 1}'])
def test_malformed_persisted_session_id_raises(monkeypatch: pytest.MonkeyPatch, corrupt: bytes) -> None:
    """On a thread WITH prior turns, a malformed persisted ``.runner/session_id`` (bad JSON, an
    empty id, or a missing key) is a loud protocol error rather than a silent fresh session
    (agent.py ~716-719)."""
    _settings(monkeypatch)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    app = build_local_app()
    key = workspace_key_for("claude_code", "t1")

    async def _turn_then_corrupt() -> None:
        await _astream(app, user_message=TemplatedText(content="turn1"), thread_id="t1")  # creates the session id file
        session = live_sessions_module.LIVE_SESSIONS[key]
        await session.put_file(".runner/session_id", corrupt)
        await _astream(app, user_message=TemplatedText(content="turn2"), thread_id="t1")  # reads the corrupted file

    with pytest.raises(ProtocolError, match="malformed"):
        asyncio.run(_turn_then_corrupt())


# ---- forged / mismatched terminal record is treated as absent -----------------------


@pytest.mark.usefixtures("fake_redis")
@pytest.mark.parametrize(
    "forge",
    [
        # A stray key fails ``extra="forbid"`` schema validation → treated as absent.
        b'{"superstep_id": "%s", "structured": false, "text": "forged", "bogus": 1}',
        # A well-formed record whose ``superstep_id`` does not match the resumed one → absent.
        b'{"superstep_id": "other", "structured": false, "text": "forged"}',
    ],
)
def test_forged_terminal_record_is_ignored_and_redrives(monkeypatch: pytest.MonkeyPatch, forge: bytes) -> None:
    """A resume reads the durable record only when it schema-validates AND its
    ``superstep_id`` matches; a forged or mismatched record is treated as ABSENT, so the resume
    RE-DRIVES rather than returning garbage (agent.py ~741-744)."""
    _settings(monkeypatch)
    app = build_local_app(ask=_parking_ask)
    rebuild = {"thread_id": "tf", "options_snapshot": _RESUME_SNAPSHOT}
    resume_map = {"int-1": {"int-1": "yes"}}
    superstep_id = compute_superstep_id(["int-1"])
    key = workspace_key_for("claude_code", "tf")

    async def _drive() -> tuple[Any, Any]:
        agent = ClaudeCodeAgent()
        with tai42_app.bound(app):
            await _park_turn(monkeypatch, "tf")
            monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(RESUME_ONCE))
            first = await agent.aresume_park(rebuild_kwargs=rebuild, thread_id="tf", resume_map=resume_map)
            # Overwrite the legit record with a forged one; the redelivery must reject it.
            session = live_sessions_module.LIVE_SESSIONS[key]
            body = forge % superstep_id.encode("utf-8") if b"%s" in forge else forge
            await session.put_file(f".runner/terminal/{superstep_id}.json", body)
            monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(RESUME_REDRIVE))
            second = await agent.aresume_park(rebuild_kwargs=rebuild, thread_id="tf", resume_map=resume_map)
        return first, second

    first, second = asyncio.run(_drive())
    assert first == "done-once"
    # The forged record was ignored, so the redelivery RE-DROVE (the swapped stub's value).
    assert second == "re-driven"


def _is_resolved(entry: Any) -> bool:
    return agents_park_index().tombstone_kind(entry) == "resolved"
