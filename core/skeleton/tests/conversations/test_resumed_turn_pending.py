"""A turn that resumes a parked run learns what waits on the turn's own thread, whichever thread the park holds."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.conversations import ConversationTurnRef, reset_conversation_turn, set_conversation_turn
from tai42_contract.interactions import AnswerFormat, InteractionRequest, ResumeItem
from tai42_contract.states import StateContext, SubjectCandidates

from tai42_skeleton.app import instance
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_due, continuation_frame
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.states.context import state_context

from .._fakes.mcp_surface import clean_server
from .._interactions_store import configure_interactions_store
from ..interactions._continuation_support import bind_no_identity
from .conftest import LuaEnv, _channel_route, create_record

pytestmark = pytest.mark.usefixtures(clean_server.__name__)

_ADDRESS = "+15550002222"
_TURN_THREAD = route_thread_id("line", _ADDRESS)
_OTHER_THREAD = route_thread_id("line", "+15550003333")


@pytest.fixture
def parks(monkeypatch, fake_redis, fake_client_ctx) -> InteractionStore:
    """The interactions store a visit resumes from, on the interactions fake."""
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    for module in (visit_module, continuation_module, continuation_due, delivery_ladder_module):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
    return InteractionStore(settings.key_prefix)


def _context(door: str, thread: str | None) -> StateContext:
    candidates = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pA"})
    return StateContext(door=door, candidates=candidates, thread=thread)


def _parked(store: InteractionStore, thread: str | None) -> InteractionRequest:
    now = datetime.now(UTC)
    expiry = now + timedelta(minutes=60)
    return InteractionRequest(
        interaction_id="i1",
        group_id="g1",
        question="proceed?",
        answer_format=AnswerFormat.FREE,
        reply_to=store.reply_key("i1"),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        to="caller",
        continuation_tool="pending_reader",
        continuation_identity="svc-key",
        continuation_state_context=_context("hook:fire" if thread is None else "channel:twilio", thread),
        expiry_at=expiry,
    )


async def _accept(lua_env: LuaEnv, message_id: str, created_at: float) -> None:
    record = ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel:twilio",
        thread_id=_TURN_THREAD,
        client_address=_ADDRESS,
        our_identity="+15550001111",
        provider_message_id=f"PID-{message_id}",
        origin="client",
        inbound_text=message_id,
        delivery_status=DeliveryStatus.ACCEPTED,
        created_at=created_at,
        updated_at=created_at,
    )
    await create_record(lua_env.store, record, intake_token="w")


@pytest.mark.parametrize(
    "park_thread",
    [
        pytest.param(_TURN_THREAD, id="the-turns-thread"),
        pytest.param(None, id="no-thread"),
        pytest.param(_OTHER_THREAD, id="another-thread"),
    ],
)
async def test_a_resumed_run_sees_the_newer_message_on_the_turns_thread(lua_env, parks, fake_redis, park_thread):
    await lua_env.manager.put_route(_channel_route())
    now = time.time()
    await _accept(lua_env, "lead", now)
    await _accept(lua_env, "newer", now + 1)
    await parks.add(fake_redis, _parked(parks, park_thread), idle_ttl=86400, to="caller")
    manifest = Manifest.model_validate(
        {"tools": [{"title": "pending", "module": "tests.app._fixtures.pending_reader"}]}
    )

    async with instance.app.app_context(manifest):
        token = set_conversation_turn(ConversationTurnRef(message_id="lead", route_name="line"))
        try:
            with state_context(_context("channel:twilio", _TURN_THREAD)):
                outcome = await visit_module.visit(
                    target_name="t",
                    cancel=[],
                    resume=[ResumeItem(id="i1", payload={"value": 1})],
                    start=None,
                    extras={},
                )
        finally:
            reset_conversation_turn(token)

    assert outcome.action == "resumed"
    assert outcome.result == ["newer"]
