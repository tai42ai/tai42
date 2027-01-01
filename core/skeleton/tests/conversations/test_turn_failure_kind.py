"""The ``failure_kind`` of the ``conversations_turn_failed`` event: what the platform knows where it makes the
failure, and ``other`` for the rest; it is told by the event alone, never kept on the stored record."""

from __future__ import annotations

from typing import Any, cast

import pytest
from tai42_contract.interactions import PARK_COMPLETION_FAILED, PARK_COMPLETION_SUCCEEDED, RunTerminalFailed

from tai42_skeleton.conversations.turn import answer_media, route_identity, session_turn, tool_turn
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.conversations.turn.failed_turn import TURN_FAILED_EVENT_TOPIC
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.interactions.media_claims import MediaRefusedError
from tai42_skeleton.operations.errors import NotFoundError, PermissionDeniedError

from .._fakes.hooks_manager import RecordingHooksManager
from .conftest import (
    FakeChannel,
    FakeManager,
    _channel_route,
    _create_stranded_intake,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
)
from .failing_turns import OUTCOME, accept_turn, fire_in_delivery, raising
from .session_delivery import FakeSessions, accept_message, serve_sessions


def _raising(error: BaseException) -> Any:
    async def raises(*args: Any, **kwargs: Any) -> Any:
        raise error

    return raises


@pytest.fixture
def hooks(monkeypatch: pytest.MonkeyPatch, conversations_env: Any) -> RecordingHooksManager:
    manager = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: manager)
    return manager


def _kinds(hooks: RecordingHooksManager) -> list[str]:
    return [event.payload["failure_kind"] for event in hooks.events if event.topic == TURN_FAILED_EVENT_TOPIC]


def _tool_line(monkeypatch: pytest.MonkeyPatch, tool: Any = lambda _kw: "unreachable", **route: Any) -> None:
    _wire(monkeypatch, FakeManager(_tool_channel_route(**route)), FakeChannel())
    _wire_tool(monkeypatch, tool)


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (RunTerminalFailed(OUTCOME), "run_failed"),
        (PermissionDeniedError("not permitted"), "denied"),
        (RuntimeError("turn denied: input refused"), "other"),
    ],
    ids=["a failed run", "a denied run", "any other error, whatever its text"],
)
async def test_what_a_tool_raises(hooks, monkeypatch, failure, kind):
    _tool_line(monkeypatch, raising(cast(Any, failure)))
    await accept_turn()
    assert _kinds(hooks) == [kind]


async def test_a_refused_bind_is_denied(hooks, monkeypatch):
    _tool_line(monkeypatch)
    monkeypatch.setattr(route_identity, "check_act", _raising(PermissionDeniedError("not permitted")))
    await accept_turn()
    assert _kinds(hooks) == ["denied"]


async def test_the_route_s_own_door_programs(hooks, monkeypatch):
    _tool_line(monkeypatch)
    monkeypatch.setattr(tool_turn, "evaluate_door_contract", _raising(ValueError("no such field")))
    await accept_turn()
    assert _kinds(hooks) == ["door_contract_failed"]


async def test_a_result_the_route_cannot_map(hooks, monkeypatch):
    _tool_line(monkeypatch, lambda _kw: {"count": 42}, reply_expr=".count")
    await accept_turn()
    assert _kinds(hooks) == ["reply_failed"]


async def test_an_answer_naming_a_media_it_cannot_take(hooks, monkeypatch):
    def refusing(media_ids: Any, *, message_id: str, principal: str | None) -> Any:
        raise MediaRefusedError("no such media")

    _tool_line(monkeypatch, lambda _kw: "fine")
    monkeypatch.setattr(answer_media, "claimed_message_media", refusing)
    await accept_turn()
    assert _kinds(hooks) == ["reply_failed"]


@pytest.mark.parametrize("refusal", [NotFoundError("no session"), MediaRefusedError("no such media")])
async def test_an_input_its_session_refuses(hooks, monkeypatch, refusal):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    serve_sessions(monkeypatch, FakeSessions(delivered=[refusal]))
    await accept_message()
    assert _kinds(hooks) == ["input_refused"]


async def test_a_delivery_to_a_session_that_breaks(hooks, monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    serve_sessions(monkeypatch, FakeSessions())
    monkeypatch.setattr(session_turn, "_delivered", _raising(RuntimeError("the store went away")))
    await accept_message()
    assert _kinds(hooks) == ["other"]


async def test_a_stranded_turn(hooks, monkeypatch, conversations_env):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")
    assert await store.claim_inbound("twilio", "PID1", "stranded") == "stranded"
    await redrive_module.redrive_accepted()
    await _settle()
    assert _kinds(hooks) == ["interrupted"]


@pytest.mark.parametrize(
    ("status", "result", "kind"),
    [(PARK_COMPLETION_FAILED, OUTCOME, "run_failed"), (PARK_COMPLETION_SUCCEEDED, {"count": 42}, "reply_failed")],
)
async def test_a_parked_turn_s_late_end(hooks, monkeypatch, status, result, kind):
    _tool_line(monkeypatch, reply_expr=".count")
    await fire_in_delivery(
        completion_delivery_module.deliver_tool_completion,
        thread_id="bridge:tool-line:+15550002222",
        route_name="tool-line",
        client_address="+15550002222",
        completion_id="c-1",
        result=result,
        status=status,
        inbound_kind="message",
        target_name="echo-tool",
    )
    await _settle()
    assert _kinds(hooks) == [kind]


async def test_the_stored_record_does_not_hold_the_kind(hooks, monkeypatch):
    _tool_line(monkeypatch, raising(RunTerminalFailed(OUTCOME)))
    record = await _store().get_record(await accept_turn())
    assert record is not None
    assert record.failure_kind is None
    assert "failure_kind" not in record.model_dump()
