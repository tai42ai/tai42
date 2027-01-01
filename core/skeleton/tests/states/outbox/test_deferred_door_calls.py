"""A send to a conversation deferred until after the reply, on real Postgres: what its hourly limit counts."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from tai42_contract.states.errors import StatePendingSaveFailedError
from tai42_contract.states.models import StateContext, SubjectCandidates
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app.instance import app
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.turn.api_door import submit_api_message
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox import loud as loud_mod
from tai42_skeleton.states.outbox.apply import run_calls
from tai42_skeleton.states.outbox.drain import run_entry_drain

from ..._fakes.caller_identity import deployment_caller
from ...conversations.conftest import (
    FakeManager,
    _accepting_callback,
    _connected,
    _FakeTools,
    _settle,
    _store,
    _tool_api_route,
    _wire,
    _wire_tool,
    serve_conversations_from_fake_redis,
)
from .conftest import OutboxBed, execute, set_states_env

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("process_app_bound", "door_context", "as_the_platform", "access_control_off"),
]

_DOORS_MANIFEST = {
    "tools": [
        {
            "title": "doors",
            "module": "tai42_skeleton.tools.builtin.doors",
            "include": ["send_conversation_event"],
        }
    ]
}


@dataclass
class Line:
    """The api route ``tool-api`` served by the started app, its target's calls and the failed saves told of."""

    bed: OutboxBed
    target: _FakeTools
    notices: list[int] = field(default_factory=list)
    events: list[tuple[str, Any]] = field(default_factory=list)

    async def message(self, user: str) -> str:
        """Send one message of ``user`` under the deployment, run its turn, and return its thread's id."""
        sent = await submit_api_message(
            "tool-api", user, "hi", DEPLOYMENT_PRINCIPAL, wait_seconds=0, client_connected=_connected
        )
        await _settle()
        return sent.thread_id

    async def send_after_the_reply(self, thread_id: str, event_id: str) -> int:
        """Defer an event into ``thread_id`` from a turn of that chat, run the deferred call; the save's id."""
        event = {"event_id": event_id, "kind": "provider.update"}
        arguments = {"route_name": "tool-api", "event": event, "thread_id": thread_id}
        with deployment_caller(), state_context(_turn_of(thread_id)):
            save = await self.bed.enqueue(calls=(("send_conversation_event", arguments),))
        await run_calls(self.bed.svc, save)
        await _settle()
        return save


def _turn_of(thread_id: str) -> StateContext:
    return StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="tool", target_name="echo-tool", by_kind={}),
        thread=thread_id,
    )


@pytest.fixture
async def line(bed: OutboxBed, surface: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Line]:
    async with app.app_context(Manifest.model_validate(_DOORS_MANIFEST)):
        redis = serve_conversations_from_fake_redis(monkeypatch)
        reset_all_settings()
        _wire(monkeypatch, FakeManager(_tool_api_route()))
        redis.seed_route("tool-api")
        monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
        served = Line(bed=bed, target=_wire_tool(monkeypatch, lambda kw: "handled"))

        async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
            served.notices.append(save_id)

        async def _emit(topic: str, payload: dict[str, Any], *, failure_desc: str) -> None:
            served.events.append((topic, payload["save_id"]))

        monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
        monkeypatch.setattr(loud_mod, "emit_platform_event", _emit)
        yield served


def _allow(monkeypatch: pytest.MonkeyPatch, **turns_per_hour: str) -> None:
    """Set the named hourly limits, every bucket unspent, and one attempt for a deferred call."""
    for name, value in turns_per_hour.items():
        monkeypatch.setenv(name, value)
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="1")
    caps_module._CAPS_CACHE.clear()


async def test_a_deferred_send_goes_when_the_lines_users_allowance_is_used_up(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow(monkeypatch, CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR="1")
    chat = await line.message("u-7")
    with pytest.raises(caps_module.AddressRateLimitedError):
        await line.message("u-8")

    save = await line.send_after_the_reply(chat, "evt-1")

    assert await execute("SELECT status, failed_phase, last_error FROM state_outbox WHERE id = %s", (save,)) == []
    assert len(line.target.calls) == 2
    event = await _store().get_event_owner("tool-api", "evt-1")
    assert event is not None
    record = await _store().get_record(event)
    assert record is not None
    assert record.submitted_by == DEPLOYMENT_PRINCIPAL
    with state_context(_turn_of(chat)):
        async with run_entry_drain():
            pass


async def test_a_deferred_loop_into_one_conversation_stops_at_its_own_count_and_the_operator_sees_the_failed_save(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow(monkeypatch, CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR="2", CONVERSATIONS_DEFERRED_TURNS_PER_HOUR="2")
    chat = await line.message("u-7")

    for event_id in ("evt-1", "evt-2"):
        sent = await line.send_after_the_reply(chat, event_id)
        assert await line.bed.status(sent) is None
    assert len(line.target.calls) == 3

    refused = await line.send_after_the_reply(chat, "evt-3")
    rows = await execute("SELECT status, failed_phase, last_error FROM state_outbox WHERE id = %s", (refused,))
    assert [row[:2] for row in rows] == [("failed", "calls")]
    assert "AddressRateLimitedError" in rows[0][2]
    assert chat in rows[0][2]
    assert line.notices == [refused]
    assert line.events == [("states_outbox_save_failed", str(refused))]
    with state_context(_turn_of(chat)), pytest.raises(StatePendingSaveFailedError) as held:
        async with run_entry_drain():
            pytest.fail("the body must not run on a held subject")
    assert held.value.extra == {"save_id": str(refused)}

    # The user's own message is admitted by a count of its own.
    assert await line.message("u-7") == chat
