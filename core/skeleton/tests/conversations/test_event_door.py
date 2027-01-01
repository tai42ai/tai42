"""The doors of an event, ``submit_event`` and ``accept_reaction``: the payload, delivery, idempotency and guards."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest
from fastmcp.tools import Tool
from tai42_contract.app import TaiApp
from tai42_contract.channels import MessageReactionIn
from tai42_contract.conversations import (
    ConversationEvent,
    ConversationEventSubmission,
    Person,
    PersonAddress,
    ReactionRateLimitedError,
    TargetConversationConfig,
    ThreadQueueOverflowError,
)
from tai42_contract.errors import ServerReloadingError
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations.caps import AddressAdmission
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import PERSON_THREAD_PREFIX
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import admission as admission_module
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import errors as errors_module
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import keys as keys_module
from tai42_skeleton.conversations.turn import pairing as pairing_module
from tai42_skeleton.conversations.turn import target as target_module
from tai42_skeleton.presets.bind import preset_bind

from .._fakes.edge_run import edge_run
from .conftest import (
    DeclaresNoRunKind,
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _connected,
    _mode_store,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
    _wire_tool,
    serve_stores,
    serve_tool,
)


def _event(event_id: str = "evt-1", kind: str = "provider.update", payload: dict | None = None) -> ConversationEvent:
    return ConversationEvent(event_id=event_id, kind=kind, payload=payload or {})


async def test_the_event_door_turn_runs_in_its_own_run_context(conversations_env, monkeypatch):
    # The in-process event door's turn is a NEW root: submitted from a caller carrying its own
    # run-delivery context, the detached turn does not inherit it. Its DOOR frame mints its OWN
    # run-delivery id and reads the ROUTE's completion address (never the caller's), so its
    # terminal is keyed to the route's completion rather than the caller's run.
    from tai42_contract.tools import get_run_delivery, get_run_delivery_id, tool_call_frame

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)

    seen: dict = {}

    class _CapturingTools(DeclaresNoRunKind):
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None):
            seen["run_delivery_id"] = get_run_delivery_id()
            seen["delivery"] = get_run_delivery()
            self.calls.append(arguments)
            return "handled"

    monkeypatch.setattr(accessors_module, "_tools", lambda: _CapturingTools())

    with tool_call_frame(name="caller_run"):
        caller_run_id = get_run_delivery_id()
        caller_delivery = get_run_delivery()
        await event_door_module.submit_event(
            "tool-line",
            _event_submission(address="+15550002222", event=_event()),
            "svc-int",
            client_connected=_connected,
        )
    await _settle()

    assert caller_run_id is not None
    assert caller_delivery is None  # the caller bound no completion address
    assert seen["run_delivery_id"] is not None
    assert seen["run_delivery_id"] != caller_run_id  # the turn minted its own id
    assert seen["delivery"] is not None  # the turn read the route's own completion, not the caller's


def _event_submission(
    *,
    address: str | None = None,
    thread_id: str | None = None,
    event: ConversationEvent | None = None,
    wait_seconds: int = 0,
) -> ConversationEventSubmission:
    return ConversationEventSubmission(
        address=address, thread_id=thread_id, event=event or _event(), wait_seconds=wait_seconds
    )


async def _seed_channel_thread(
    monkeypatch, fake, channel: FakeChannel, *, seed_result: object = "seed", medium_message_id: str | None = None
) -> str:
    """Open the ``tool-line`` channel thread with one ordinary message turn, returning its
    id. The caller re-wires its own tool afterwards (monkeypatch replaces the seed tool).
    ``seed_result`` is the seed tool's result; a route whose ``reply_expr`` reads into the
    result passes one it maps, so the seed turn answers. ``medium_message_id`` is the id the
    medium gave the seed message. ``fake`` is the record redis: its
    routing row must exist for the create to index the thread (the same row the real
    conversations manager plants at route create)."""
    fake.seed_route("tool-line")
    _wire_tool(monkeypatch, lambda kw: seed_result)
    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hello",
        "SEED",
        medium_message_id=medium_message_id,
        reply_to_medium_message_id=None,
    )
    await _settle()
    channel.sends.clear()
    return "bridge:tool-line:+15550002222"


async def test_turn_block_on_the_event_door(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    thread_id = await _seed_channel_thread(monkeypatch, conversations_env, channel)

    tools = _wire_tool(monkeypatch, lambda kw: "handled")
    submission = _event_submission(address="+15550002222", event=_event(payload={"amount": 5}))
    result = await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await _settle()

    kwargs = tools.calls[-1]["arguments"]
    # An event turn nulls message/sender and carries the structured event; the default kwargs
    # still carry the line (our_identity/channel) and route the event arrived on, and the turn
    # block names the event id and an ``event:{kind}`` source.
    assert kwargs["message"] is None
    assert kwargs["sender"] is None
    assert kwargs["our_identity"] == "+15550001111"
    assert kwargs["channel"] == "twilio"
    assert kwargs["route"] == "tool-line"
    assert kwargs["turn"] == {
        "id": result.message_id,
        "inbound": {"id": "evt-1", "kind": "event", "source": "event:provider.update"},
        "address": "+15550002222",
        "subject": {
            "target_kind": "tool",
            "target_name": "echo-tool",
            "person": None,
            "thread": thread_id,
            "locale": None,
        },
        "reply_window": {"state": "none", "closes_at": None},
        "unseen": {"truncated": False, "entries": []},
        "lines": [],
    }
    assert kwargs["event"] == {"id": "evt-1", "kind": "provider.update", "payload": {"amount": 5}}
    assert result.thread_id == thread_id


async def test_event_door_start_expr_reads_the_route_name(conversations_env, monkeypatch):
    # The route name rides the event-door payload too — never nulled — so an event route's
    # start_expr can read ``.route`` and tell several routes apart, the same as a message turn.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr="{r: .route}")
    _wire(monkeypatch, FakeManager(route), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)

    tools = _wire_tool(monkeypatch, lambda kw: "handled")
    submission = _event_submission(address="+15550002222", event=_event(payload={"amount": 5}))
    await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await _settle()

    assert tools.calls[-1]["arguments"] == {"r": "tool-line"}


async def test_event_channel_thread_delivers_the_reply_to_the_address(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)
    channel.sends.clear()

    _wire_tool(monkeypatch, lambda kw: f"event {kw['event']['kind']} handled")
    submission = _event_submission(address="+15550002222", event=_event())
    result = await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await _settle()

    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.inbound_kind == "event"
    assert record.answer_status == "answered"
    assert record.answer == "event provider.update handled"
    assert record.delivery_status is DeliveryStatus.DELIVERED
    # The reply went to the thread's address, from the route identity.
    assert channel.sends[-1].recipient == "+15550002222"
    assert channel.sends[-1].sender_identity == "+15550001111"


async def test_event_channel_record_carries_no_caller_principal_and_a_submitted_by(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)
    _wire_tool(monkeypatch, lambda kw: "ok")

    result = await event_door_module.submit_event(
        "tool-line", _event_submission(address="+15550002222", event=_event()), "svc-int", client_connected=_connected
    )
    await _settle()

    record = await _store().get_record(result.message_id)
    assert record is not None
    # A channel-target event record honours _new_record's door invariant (no caller_principal)
    # while recording its authorizer in the generic ``submitted_by`` provenance field.
    assert record.caller_principal is None
    assert record.submitted_by == "svc-int"


async def test_event_redelivery_returns_the_original_id_and_runs_one_turn(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    submission = _event_submission(address="+15550002222", event=_event(event_id="evt-42"))
    first = await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await _settle()
    second = await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await _settle()

    assert first.message_id == second.message_id
    assert len(tools.calls) == 1  # the redelivery started no second turn


async def test_event_api_thread_posts_a_signed_callback(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    conversations_env.seed_route("tool-api")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    # Open the api thread with an ordinary api message.
    _wire_tool(monkeypatch, lambda kw: "seed")
    await api_door_module.submit_api_message(
        "tool-api", "u-7", "hi", "alice", wait_seconds=0, client_connected=_connected
    )
    await _settle()

    posted: list = []

    monkeypatch.setattr(
        delivery_api_module,
        "_post_callback",
        _accepting_callback(posted, record=lambda url, body, signature: (url, signature, json.loads(body))),
    )
    _wire_tool(monkeypatch, lambda kw: "event answer")
    result = await event_door_module.submit_event(
        "tool-api", _event_submission(address="alice/u-7", event=_event()), "alice", client_connected=_connected
    )
    assert result.answer is None  # 202: the answer is delivered out of band
    await _settle()

    assert len(posted) == 1  # exactly one callback, no double-fire
    url, signature, sent = posted[0]
    assert url == "https://cb.example/x"
    assert signature.startswith("sha256=")
    assert sent == {
        "message_id": result.message_id,
        "thread_id": result.thread_id,
        "status": "answered",
        "answer": "event answer",
    }


async def test_event_api_thread_inline_wait_returns_the_answer_and_suppresses_the_callback(
    conversations_env, monkeypatch
):
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    conversations_env.seed_route("tool-api")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    _wire_tool(monkeypatch, lambda kw: "seed")
    await api_door_module.submit_api_message(
        "tool-api", "u-7", "hi", "alice", wait_seconds=0, client_connected=_connected
    )
    await _settle()

    posted: list = []
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))
    _wire_tool(monkeypatch, lambda kw: "inline answer")
    result = await event_door_module.submit_event(
        "tool-api",
        _event_submission(address="alice/u-7", event=_event(), wait_seconds=WAIT_TIMEOUT_S),
        "alice",
        client_connected=_connected,
    )
    await _settle()

    assert result.answer is not None
    assert result.answer.answer == "inline answer"
    assert posted == []  # the sync wait delivered it; no callback fired


async def test_an_event_s_sync_wait_ends_at_the_route_s_own_max(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_api_route().model_copy(update={"sync_wait_max_seconds": 1})))
    conversations_env.seed_route("tool-api")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    _wire_tool(monkeypatch, lambda kw: "seed")
    await api_door_module.submit_api_message(
        "tool-api", "u-7", "hi", "alice", wait_seconds=0, client_connected=_connected
    )
    await _settle()

    release = asyncio.Event()

    class _HeldTool(DeclaresNoRunKind):
        async def run_tool(
            self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None
        ) -> str:
            await park_until(release)
            return "late answer"

    serve_tool(monkeypatch, _HeldTool())
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        result = await event_door_module.submit_event(
            "tool-api",
            _event_submission(address="alice/u-7", event=_event(), wait_seconds=99999),
            "alice",
            client_connected=_connected,
        )

    assert result.answer is None
    release.set()
    await _settle()


async def test_event_api_thread_gone_client_falls_to_the_callback(conversations_env, monkeypatch):
    # The event turn finishes inside the window but the client has hung up (probe False): the
    # inline claim is NOT taken, so no inline answer is returned and the answer is delivered by
    # exactly one signed callback — the same precondition the message door applies.
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    conversations_env.seed_route("tool-api")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    _wire_tool(monkeypatch, lambda kw: "seed")
    await api_door_module.submit_api_message(
        "tool-api", "u-7", "hi", "alice", wait_seconds=0, client_connected=_connected
    )
    await _settle()

    posted: list = []

    monkeypatch.setattr(
        delivery_api_module,
        "_post_callback",
        _accepting_callback(posted, record=lambda url, body, signature: (url, signature)),
    )
    _wire_tool(monkeypatch, lambda kw: "event answer")

    async def _gone() -> bool:
        return False

    result = await event_door_module.submit_event(
        "tool-api",
        _event_submission(address="alice/u-7", event=_event(), wait_seconds=WAIT_TIMEOUT_S),
        "alice",
        client_connected=_gone,
    )
    await _settle()

    assert result.answer is None  # no inline answer written to a gone client
    assert len(posted) == 1  # delivered by exactly one signed callback
    assert posted[0][1].startswith("sha256=")


async def test_event_channel_thread_never_posts_a_callback(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)
    _wire_tool(monkeypatch, lambda kw: "ok")
    posted: list = []
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))
    await event_door_module.submit_event(
        "tool-line", _event_submission(address="+15550002222", event=_event()), "svc-int", client_connected=_connected
    )
    await _settle()

    assert posted == []  # a channel-target event delivers to the address, never a callback


async def test_event_unknown_thread_raises_thread_not_found(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_channel_route()))
    _wire_tool(monkeypatch, lambda kw: "ok")
    with pytest.raises(errors_module.ThreadNotFoundError):
        await event_door_module.submit_event(
            "tool-line",
            _event_submission(address="+15559998888", event=_event()),
            "svc-int",
            client_connected=_connected,
        )


async def test_event_unknown_thread_id_raises_thread_not_found(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_channel_route()))
    _wire_tool(monkeypatch, lambda kw: "ok")
    with pytest.raises(errors_module.ThreadNotFoundError):
        await event_door_module.submit_event(
            "tool-line",
            _event_submission(thread_id="bridge:tool-line:nobody", event=_event()),
            "svc-int",
            client_connected=_connected,
        )


def _seed_multichannel_linked_person(monkeypatch, fake, *, pid: str = "person-xyz") -> Person:
    """Seed a 2-address LINKED person on the multichannel ``tool-line`` (``tool``/``echo-tool``)
    target and wire the person store to ``fake``. The channel address ``+15550002222`` indexes
    to the person, so any turn on that address aggregates to the ``@person`` thread."""
    monkeypatch.setattr(persons_module, "client_ctx", client_ctx_yielding(fake))
    fake.seed_route("tool-line")  # the routing row a create indexes the thread under
    settings = ConversationsSettings()
    now = datetime.now(UTC)
    channel_addr = PersonAddress(
        door="channel:twilio",
        routes=["tool-line"],
        our_identity="+15550001111",
        address="+15550002222",
        linked_at=now,
    )
    api_addr = PersonAddress(
        door="api:conversations-messages", routes=["tool-api"], our_identity=None, address="alice/u7", linked_at=now
    )
    person = Person(
        person_id=pid, target_kind="tool", target_name="echo-tool", created_at=now, addresses=[channel_addr, api_addr]
    )
    fake._strings[settings.keyspace.person_key(pid)] = person.model_dump_json()
    dak = json.dumps(["channel:twilio", "+15550001111", "+15550002222"], separators=(",", ":"))
    fake._hashes.setdefault(settings.keyspace.person_index_key("tool", "echo-tool"), {})[dak] = pid
    config = TargetConversationConfig(target_kind="tool", target_name="echo-tool", multichannel=True)
    fake.seed_target_config(config)
    return person


async def test_event_on_a_linked_person_thread_carries_the_person_fields_like_a_message(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".")  # identity expr surfaces the whole payload
    _wire(monkeypatch, FakeManager(route), channel)
    _seed_multichannel_linked_person(monkeypatch, conversations_env)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    # A message turn on the linked address aggregates to the @person thread and carries the
    # person fields in its payload.
    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    message_kwargs = tools.calls[-1]["arguments"]
    assert message_kwargs["thread_id"].startswith(PERSON_THREAD_PREFIX)
    assert message_kwargs["person_id"] == "person-xyz"
    assert len(message_kwargs["person_addresses"]) == 2

    # An event to the SAME thread carries identical person fields.
    result = await event_door_module.submit_event(
        "tool-line", _event_submission(address="+15550002222", event=_event()), "svc-int", client_connected=_connected
    )
    await _settle()
    event_kwargs = tools.calls[-1]["arguments"]
    assert event_kwargs["thread_id"] == message_kwargs["thread_id"]
    assert event_kwargs["person_id"] == message_kwargs["person_id"]
    assert event_kwargs["person_addresses"] == message_kwargs["person_addresses"]
    assert result.thread_id == message_kwargs["thread_id"]


async def test_a_pairing_code_in_an_event_turns_reply_is_stored_masked_and_sent_whole(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _seed_multichannel_linked_person(monkeypatch, conversations_env)
    _wire_tool(monkeypatch, lambda kw: "send LINK-ABCD1234")

    result = await event_door_module.submit_event(
        "tool-line", _event_submission(address="+15550002222", event=_event()), "svc-int", client_connected=_connected
    )
    await _settle()

    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.answer == f"send {PAIR_CODE_MASK}"
    assert [send.message for send in channel.sends] == ["send LINK-ABCD1234"]


async def test_event_on_a_linked_person_thread_never_writes_greets_or_classifies(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".")
    manager = FakeManager(route)
    _wire(monkeypatch, manager, channel)
    _seed_multichannel_linked_person(monkeypatch, conversations_env)

    ensure_calls: list = []
    classify_calls: list = []
    greeting_calls: list = []

    class _SpyStore:
        def __init__(self, inner) -> None:
            self._inner = inner

        async def ensure_provisional(self, *args, **kwargs):
            ensure_calls.append((args, kwargs))
            return await self._inner.ensure_provisional(*args, **kwargs)

        async def get_person(self, *args, **kwargs):
            return await self._inner.get_person(*args, **kwargs)

        async def get_by_id_or_survivor(self, *args, **kwargs):
            return await self._inner.get_by_id_or_survivor(*args, **kwargs)

    serve_stores(manager, persons=_SpyStore(manager.persons))
    real_classify = target_module.classify
    monkeypatch.setattr(target_module, "classify", lambda text: classify_calls.append(text) or real_classify(text))
    real_greeting = pairing_module._greeting_and_code

    async def _greeting_spy(multichannel, route):
        greeting_calls.append(multichannel)
        return await real_greeting(multichannel, route)

    monkeypatch.setattr(pairing_module, "_greeting_and_code", _greeting_spy)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    # A message turn establishes the @person thread AND runs the person-write path.
    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert ensure_calls  # the message turn wrote the person side
    assert classify_calls  # and classified the inbound text
    ensure_calls.clear()
    classify_calls.clear()
    greeting_calls.clear()

    # The event turn resolves the SAME person READ-ONLY: no provisional write, no greeting, no
    # classify — a structured event has no human sender to admit.
    await event_door_module.submit_event(
        "tool-line", _event_submission(address="+15550002222", event=_event()), "svc-int", client_connected=_connected
    )
    await _settle()
    assert ensure_calls == []
    assert classify_calls == []
    assert greeting_calls == []
    assert tools.calls[-1]["arguments"]["person_id"] == "person-xyz"


async def test_event_on_a_plain_thread_carries_no_person_fields(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".")
    _wire(monkeypatch, FakeManager(route), channel)
    # A plain (non-multichannel) thread: no person exists, so neither door carries person fields.
    await _seed_channel_thread(monkeypatch, conversations_env, channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await event_door_module.submit_event(
        "tool-line", _event_submission(address="+15550002222", event=_event()), "svc-int", client_connected=_connected
    )
    await _settle()
    kwargs = tools.calls[-1]["arguments"]
    assert not kwargs["thread_id"].startswith(PERSON_THREAD_PREFIX)
    assert "person_id" not in kwargs
    assert "person_addresses" not in kwargs


class _OrderedBlockingTools(DeclaresNoRunKind):
    """A tool registry that blocks the FIRST turn until released and records the turn kind of
    each dispatch in the order it is invoked — so the FIFO's serialization is observable."""

    def __init__(self) -> None:
        self.order: list[str] = []
        self.first_entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.calls: list[dict] = []

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None):
        self.calls.append(arguments)
        kind = arguments["turn"]["inbound"]["kind"]
        self.order.append(kind)
        if kind == "message":
            self.first_entered.set()
            await park_until(self.gate)
        return "ok"


async def test_event_runs_after_an_in_flight_message_turn_on_the_thread(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    conversations_env.seed_route("tool-line")
    tools = _OrderedBlockingTools()
    monkeypatch.setattr(accessors_module, "_tools", lambda: tools)

    # The message turn creates the thread and holds the per-thread lease inside run_tool.
    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await asyncio.wait_for(tools.first_entered.wait(), timeout=WAIT_TIMEOUT_S)

    # The event submits behind the FIFO while the message turn holds the lease.
    await event_door_module.submit_event(
        "tool-line", _event_submission(address="+15550002222", event=_event()), "svc-int", client_connected=_connected
    )
    # The event turn cannot have run yet — it is queued behind the in-flight message.
    assert tools.order == ["message"]

    tools.gate.set()
    await _settle()
    assert tools.order == ["message", "event"]  # the event ran only after the message finished


async def test_start_expr_sees_turn_and_event(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(start_expr="{tid: .turn.id, ik: .turn.inbound.kind, ev: .event}")
    _wire(monkeypatch, FakeManager(route), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    result = await event_door_module.submit_event(
        "tool-line",
        _event_submission(address="+15550002222", event=_event(payload={"n": 1})),
        "svc-int",
        client_connected=_connected,
    )
    await _settle()

    kwargs = tools.calls[-1]["arguments"]
    assert kwargs["tid"] == result.message_id
    assert kwargs["ik"] == "event"
    assert kwargs["ev"] == {"id": "evt-1", "kind": "provider.update", "payload": {"n": 1}}


class _PayloadArgSupport:
    def __init__(self, payload_arg: str) -> None:
        self.payload_arg = payload_arg


class _BindTools:
    def __init__(self, tool: Tool) -> None:
        self._tool = tool

    async def get_tool(self, key: str) -> Tool:
        return self._tool


class _BindPresets:
    def __init__(self, support: object) -> None:
        self._support = support

    def input_schema_support(self, base_tool: str) -> object:
        return self._support


class _BindApp:
    def __init__(self, tool: Tool, support: object) -> None:
        self.tools = _BindTools(tool)
        self.presets = _BindPresets(support)


async def _payload_arg_preset_tool(received: dict) -> Tool:
    """A real preset bind of a base tool that declares a single ``payload_arg`` (here
    ``run_kwargs``): the caller object is validated against a permissive input_schema and
    routed under that arg — exactly how a preset target receives a conversation turn's
    kwargs, whatever the consumer names its argument."""

    def relay(run_kwargs: dict) -> dict:
        received.clear()
        received.update(run_kwargs)
        return {"echo": run_kwargs}

    base = Tool.from_function(relay, name="relay")
    return await preset_bind(
        cast("TaiApp", _BindApp(base, _PayloadArgSupport("run_kwargs"))),
        "relay",
        {},
        name="conv-preset",
        input_schema={"type": "object"},
    )


class _PresetTools(DeclaresNoRunKind):
    """Runs the conversation turn's kwargs through the real preset bind."""

    def __init__(self, tool: Tool) -> None:
        self._tool = tool

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None):
        return (await edge_run(self._tool, arguments)).structured_content


async def test_preset_target_sees_turn_and_event_under_its_payload_arg(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(target_name="relay", reply_expr=".echo.turn.id")
    _wire(monkeypatch, FakeManager(route), channel)
    thread_id = await _seed_channel_thread(
        monkeypatch, conversations_env, channel, seed_result={"echo": {"turn": {"id": "seed"}}}
    )

    received: dict = {}
    tool = await _payload_arg_preset_tool(received)
    monkeypatch.setattr(accessors_module, "_tools", lambda: _PresetTools(tool))

    result = await event_door_module.submit_event(
        "tool-line",
        _event_submission(address="+15550002222", event=_event(payload={"n": 1})),
        "svc-int",
        client_connected=_connected,
    )
    await _settle()

    # The preset's base tool received the whole turn payload under its payload_arg.
    assert received["turn"] == {
        "id": result.message_id,
        "inbound": {"id": "evt-1", "kind": "event", "source": "event:provider.update"},
        "address": "+15550002222",
        "subject": {
            "target_kind": "tool",
            "target_name": "relay",
            "person": None,
            "thread": thread_id,
            "locale": None,
        },
        "reply_window": {"state": "none", "closes_at": None},
        "unseen": {"truncated": False, "entries": []},
        "lines": [],
    }
    assert received["event"] == {"id": "evt-1", "kind": "provider.update", "payload": {"n": 1}}
    assert received["message"] is None
    # The reply mapped .echo.turn.id back through, proving the id round-tripped the turn.
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.answer == result.message_id


async def test_a_rate_capped_event_never_burns_the_idempotency_key(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    # Drain the event caller's api bucket, so the FIRST submission is rate-capped.
    caps = caps_module.get_turn_caps()
    assert caps.admit_address(keys_module._api_bucket_key("tool-line", "svc-int")) is AddressAdmission.ADMIT
    submission = _event_submission(address="+15550002222", event=_event(event_id="evt-99"))
    with pytest.raises(caps_module.AddressRateLimitedError):
        await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)

    # The refused admission wrote nothing — the key is unclaimed.
    assert await _store().get_event_owner("tool-line", "evt-99") is None

    # A retry with a fresh budget runs exactly one turn (the key was never burned).
    caps_module._CAPS_CACHE.clear()
    result = await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await _settle()
    assert len(tools.calls) == 1
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.answer_status == "answered"


@pytest.mark.parametrize("by", ["address", "thread_id"])
async def test_an_api_thread_is_reached_as_listed_by_another_principal_and_never_by_the_bare_user_id(
    conversations_env, monkeypatch, by
):
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    conversations_env.seed_route("tool-api")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    _wire_tool(monkeypatch, lambda kw: "ok")
    # alice opens an api thread naming end user u-7.
    seed = await api_door_module.submit_api_message(
        "tool-api", "u-7", "hi", "alice", wait_seconds=0, client_connected=_connected
    )
    await _settle()

    # The end-user id alone is no address the listing shows: nothing is joined to it.
    with pytest.raises(errors_module.ThreadNotFoundError):
        await event_door_module.submit_event(
            "tool-api", _event_submission(address="u-7", event=_event()), "bob", client_connected=_connected
        )

    if by == "address":
        listed = _event_submission(address="alice/u-7", event=_event())
    else:
        listed = _event_submission(thread_id=seed.thread_id, event=_event())
    result = await event_door_module.submit_event("tool-api", listed, "bob", client_connected=_connected)
    await _settle()
    record = await _store().get_record(result.message_id)
    assert record is not None
    # The record satisfies _new_record's api-door invariant: it carries the thread's
    # principal (alice), and records bob as the authorizer.
    assert record.caller_principal == "alice"
    assert record.submitted_by == "bob"


async def test_event_in_manual_mode_is_recorded_and_runs_no_turn(conversations_env, monkeypatch):

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)
    await _mode_store().set_mode("bridge:tool-line:+15550002222", "manual")
    tools = _wire_tool(monkeypatch, lambda kw: "should not run")

    result = await event_door_module.submit_event(
        "tool-line", _event_submission(address="+15550002222", event=_event()), "svc-int", client_connected=_connected
    )
    await _settle()

    # Manual mode suppresses the turn exactly as for a message: the event is recorded silent.
    assert tools.calls == []
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.inbound_kind == "event"
    assert record.delivery_status is DeliveryStatus.SILENT


async def test_event_on_an_unknown_route_is_refused(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_channel_route()))
    with pytest.raises(errors_module.ConversationRouteResolutionError):
        await event_door_module.submit_event(
            "no-such-route", _event_submission(address="x", event=_event()), "svc-int", client_connected=_connected
        )


async def test_event_with_no_caller_principal_is_refused(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_channel_route()))
    with pytest.raises(errors_module.UnauthenticatedApiCallerError):
        await event_door_module.submit_event(
            "tool-line", _event_submission(address="x", event=_event()), None, client_connected=_connected
        )


_THREAD = "bridge:tool-line:+15550002222"


def _reaction(
    event_id: str = "react-1", *, emoji: str | None = "👍", removed: bool = False, on: str = "M-seed"
) -> MessageReactionIn:
    return MessageReactionIn(event_id=event_id, emoji=emoji, removed=removed, participant="alice", medium_message_id=on)


async def _react(reaction: MessageReactionIn, *, address: str = "+15550002222", cap_key: str = "+15550002222") -> None:
    await event_door_module.accept_reaction("twilio", "+15550001111", address, cap_key, reaction)


async def _message(text: str, provider_message_id: str) -> str:
    return await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        text,
        provider_message_id,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )


async def _reaction_record(event_id: str = "react-1"):
    owner = await _store().get_event_owner("tool-line", event_id)
    assert owner is not None
    record = await _store().get_record(owner)
    assert record is not None
    return record


async def _record_ids() -> list[str]:
    return [record.message_id async for record in _store().iter_thread_records(["tool-line"], _THREAD)]


async def _open_reaction_thread(monkeypatch, fake) -> SimpleNamespace:
    """The ``tool-line`` thread holding one message the medium names ``M-seed``, its target answering "noted".

    It reads the settings, which stay cached: a limit a test names is set before it. The seed message's place under
    the cap is given back.
    """
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, fake, channel, medium_message_id="M-seed")
    caps_module._CAPS_CACHE.clear()
    tools = _wire_tool(monkeypatch, lambda kw: "noted")
    return SimpleNamespace(channel=channel, tools=tools)


@pytest.fixture
async def reaction_thread(conversations_env, monkeypatch) -> SimpleNamespace:
    """The thread of :func:`_open_reaction_thread`, under the default limits."""
    return await _open_reaction_thread(monkeypatch, conversations_env)


async def test_a_reaction_is_an_event_turn_on_the_participants_thread(reaction_thread):
    await event_door_module.accept_reaction("twilio", " +15550001111 ", " +15550002222 ", " +15550002222 ", _reaction())
    await _settle()

    payload = {
        "emoji": "👍",
        "removed": False,
        "participant": "alice",
        "message": {"message_id": "M-seed", "status": "found", "text": "hello"},
    }
    (call,) = reaction_thread.tools.calls
    assert call["arguments"]["event"] == {"id": "react-1", "kind": "reaction", "payload": payload}
    assert call["arguments"]["message"] is None
    record = await _reaction_record()
    assert record.thread_id == _THREAD
    assert record.client_address == "+15550002222"
    assert record.inbound_kind == "event"
    assert record.inbound_event == {"event_id": "react-1", "kind": "reaction", "payload": payload}
    assert record.submitted_by is None
    assert record.caller_principal is None
    # The answer goes to the participant as any answer does.
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert [(n.recipient, n.message) for n in reaction_thread.channel.sends] == [("+15550002222", "noted")]


async def test_a_reaction_on_the_platforms_own_message_carries_the_text_it_sent(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel, seed_result="the answer")
    tools = _wire_tool(monkeypatch, lambda kw: "noted")

    await _react(_reaction(on="out-1"))
    await _settle()

    assert tools.calls[-1]["arguments"]["event"]["payload"]["message"] == {
        "message_id": "out-1",
        "status": "found",
        "text": "the answer",
    }


async def test_a_removal_on_a_message_the_thread_does_not_hold_names_the_message(reaction_thread):
    await _react(_reaction(emoji=None, removed=True, on="M-unknown"))
    await _settle()

    (call,) = reaction_thread.tools.calls
    assert call["arguments"]["event"]["payload"] == {
        "emoji": None,
        "removed": True,
        "participant": "alice",
        "message": {"message_id": "M-unknown", "status": "not_found", "text": None},
    }


async def test_a_reaction_delivered_again_runs_one_turn_and_takes_no_place_under_the_cap(
    conversations_env, monkeypatch
):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    reaction_thread = await _open_reaction_thread(monkeypatch, conversations_env)
    await _react(_reaction())
    await _settle()
    await _react(_reaction())
    await _settle()

    assert len(reaction_thread.tools.calls) == 1


async def test_a_reaction_over_the_cap_leaves_no_record_no_word_and_its_event_id_free(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    reaction_thread = await _open_reaction_thread(monkeypatch, conversations_env)
    await _react(_reaction("react-1"))
    await _settle()
    reaction_thread.channel.sends.clear()
    held = await _record_ids()

    for _ in range(2):
        with pytest.raises(ReactionRateLimitedError, match="1/hour"):
            await _react(_reaction("react-2"))
    await _settle()

    assert await _record_ids() == held
    assert await _store().get_event_owner("tool-line", "react-2") is None
    assert reaction_thread.channel.sends == []
    assert len(reaction_thread.tools.calls) == 1

    caps_module._CAPS_CACHE.clear()
    await _react(_reaction("react-2"))
    await _settle()
    assert (await _reaction_record("react-2")).answer == "noted"


async def test_reactions_over_the_cap_leave_the_messages_their_places_and_their_notice(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    await _open_reaction_thread(monkeypatch, conversations_env)
    await _react(_reaction("react-1"))
    with pytest.raises(ReactionRateLimitedError):
        await _react(_reaction("react-2"))

    admitted = await _message("one", "PID1")
    shed = await _message("two", "PID2")
    await _settle()

    admitted_record = await _store().get_record(admitted)
    assert admitted_record is not None
    assert admitted_record.answer == "noted"
    shed_record = await _store().get_record(shed)
    assert shed_record is not None
    assert shed_record.answer == built_in_text("slow_down")


async def test_the_reaction_cap_counts_the_party_the_channel_names_at_the_routes_rate(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route().model_copy(update={"turns_per_hour_override": 1})
    _wire(monkeypatch, FakeManager(route), channel)
    await _seed_channel_thread(monkeypatch, conversations_env, channel)

    await _react(_reaction("react-1"), cap_key="bucket-1")
    with pytest.raises(ReactionRateLimitedError, match="1/hour"):
        await _react(_reaction("react-2"), cap_key="bucket-1")
    await _react(_reaction("react-3"), cap_key="bucket-2")
    await _settle()


async def test_a_reaction_on_a_full_thread_queue_leaves_its_event_id_free(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_THREAD_QUEUE_DEPTH", "1")
    await _open_reaction_thread(monkeypatch, conversations_env)
    caps = caps_module.get_turn_caps()
    caps.reserve_thread_slot(_THREAD)
    with pytest.raises(ThreadQueueOverflowError):
        await _react(_reaction())
    assert await _store().get_event_owner("tool-line", "react-1") is None
    caps.release_thread_slot(_THREAD)


async def test_a_reaction_from_an_address_with_no_thread_makes_none(reaction_thread):
    with pytest.raises(errors_module.ThreadNotFoundError):
        await _react(_reaction(), address="+15559998888")

    assert not await _store().thread_exists("tool-line", "bridge:tool-line:+15559998888")
    assert await _store().get_event_owner("tool-line", "react-1") is None
    assert reaction_thread.tools.calls == []


async def test_a_linked_persons_reaction_enters_the_person_thread_with_no_record_in_it(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_channel_route(start_expr=".")), FakeChannel())
    _seed_multichannel_linked_person(monkeypatch, conversations_env)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await _react(_reaction())
    await _settle()

    assert tools.calls[-1]["arguments"]["person_id"] == "person-xyz"
    assert (await _reaction_record()).thread_id.startswith(PERSON_THREAD_PREFIX)


async def test_a_reaction_to_an_identity_no_route_serves_is_refused(reaction_thread):
    with pytest.raises(errors_module.ConversationRouteResolutionError):
        await event_door_module.accept_reaction("twilio", "+15550009999", "+15550002222", "+15550002222", _reaction())


async def test_a_reaction_is_refused_while_a_config_reload_holds_the_gate(reaction_thread, monkeypatch):
    def _untouchable():
        raise AssertionError("a refused reaction must read or write nothing")

    monkeypatch.setattr(admission_module, "reload_gate", SimpleNamespace(reloading=True))
    monkeypatch.setattr(cache_module, "get_conversations_manager", _untouchable)
    with pytest.raises(ServerReloadingError):
        await _react(_reaction())
    assert await _store().get_event_owner("tool-line", "react-1") is None
