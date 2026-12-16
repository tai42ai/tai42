"""What a session's turn on a route's message holds for its reply's outcome, on a real database.

Driven through :class:`RouteTurns` as the session's holder drives it — the route's turn opened, the binding's updates
applied under the stored context at the turn's end, then what they held settled on its replies — over the real record
store on the faked Redis, the session's replies sent through the route's delivery to a fake channel, and the real
states store: an update held ``on: outcome`` applies once with the first announced status of the turn's replies, at the
reply's landing where it lands after the turn's end, under the next holder where the one that held it was lost or where
it is held again after its release, and never with the message's own record's landing; it is dropped where the clean
turn has no text or its route is gone before its reply. An update applied again changes nothing. The address's next
turn reads the state each case leaves. Each case holds on an agent- and on a session-targeted route.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from tai42_contract.channels import ChannelDeliveryError
from tai42_contract.conversations import TargetConversationConfig, channel_door
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateAttach, StateBinding, StateInjection, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.route_turn import RouteTurns
from tai42_skeleton.conversations.session_replies import send_session_reply
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.route_turn import OpenedRouteTurn, RouteTurnOpening

from ...conversations.conftest import (
    FakeChannel,
    FakeManager,
    _channel_route,
    _store,
    _wire,
    admits_no_media,
    create_record,
    opened_route_turn,
    serve_stores,
)
from ...tools._fake_states_facet import fake_app
from .conftest import OutboxBed, execute

pytestmark = pytest.mark.integration

THREAD = "bridge:line:+15550002222"
SESSION = "s-1"
_ADDRESS = "+15550002222"


class _Configs:
    def __init__(self, binding: StateBinding) -> None:
        self._binding = binding

    async def get(self, target_kind: str, target_name: str) -> TargetConversationConfig:
        return TargetConversationConfig(
            target_kind=target_kind,  # type: ignore[arg-type]
            target_name=target_name,
            state_binding=self._binding,
        )


class _Channel(FakeChannel):
    """The route's channel: each send provisional, the sends ``refuse`` numbers refused, each raising while
    ``unreachable``."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse: set[int] = set()
        self.unreachable = False

    async def notify(self, notification: Any) -> Any:
        if self.unreachable:
            raise RuntimeError("the medium is unreachable")
        if len(self.sends) in self.refuse:
            self.sends.append(notification)
            raise ChannelDeliveryError("the medium refused the reply")
        return await super().notify(notification)


@dataclass
class _Line:
    """The route's world: the bed's state its binding marks, the channel its replies go out on, its routes, and the
    id of the session's input the turn on ``m1``'s message runs."""

    bed: OutboxBed
    channel: _Channel
    manager: FakeManager
    redis: Any
    input_id: str


@pytest.fixture(params=["agent", "session"])
def target_kind(request: pytest.FixtureRequest) -> str:
    """The route's target kind: every case holds on an agent- and on a session-targeted route."""
    return str(request.param)


@pytest.fixture
async def line(
    conversations_env: Any,
    marks: OutboxBed,
    states_fake_app_bound: None,
    monkeypatch: pytest.MonkeyPatch,
    target_kind: str,
) -> _Line:
    """The ``line`` route to ``target_kind``'s target, its binding marking the reply's outcome on the bed's state.

    The binding injects the mark the record holds into the input's text and holds one update ``on: outcome``.
    """
    conversations_env.seed_route("line")
    binding = StateBinding(
        states=[
            StateAttach(
                state=marks.state,
                input_injections=[
                    StateInjection(jq=TemplatedText(content='"\\(.m.note // "none")|\\($input.text)"'), into="text")
                ],
                updates=[
                    StateUpdate(template_jq="mark", adapter=TemplatedText(content='{label: "answered"}'), on="outcome")
                ],
            )
        ]
    )
    target_name = SESSION if target_kind == "session" else "helper"
    route = _channel_route(target_kind=target_kind).model_copy(update={"target_name": target_name})  # type: ignore[arg-type]
    manager = serve_stores(FakeManager(route), target_configs=_Configs(binding))
    channel = _Channel()
    _wire(monkeypatch, manager, channel)
    monkeypatch.setattr(accessors, "_app", lambda: fake_app(marks.svc))  # type: ignore[arg-type]
    return _Line(
        bed=marks, channel=channel, manager=manager, redis=conversations_env, input_id=f"in-{uuid.uuid4().hex}"
    )


def _delivered(message_id: str, at: float, *, at_intake: bool = False) -> ConversationRecord:
    """A message delivered as the session's input: ``silent``, its reply the session's, ``target_action`` ``none``.

    ``at_intake`` seeds it before its delivery's write landed: no outcome yet.
    """
    landing: dict[str, Any] = (
        {"delivery_status": DeliveryStatus.ACCEPTED}
        if at_intake
        else {
            "delivery_status": DeliveryStatus.SILENT,
            "reply_pending": True,
            "target_action": "none",
            "target_kind": "session",
            "target_name": SESSION,
        }
    )
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=THREAD,
        client_address=_ADDRESS,
        our_identity="+15550001111",
        provider_message_id=f"P-{message_id}",
        origin="client",
        inbound_text=f"text {message_id}",
        created_at=at,
        updated_at=at,
        **landing,
    )


async def _seeded(record: ConversationRecord) -> None:
    lease = "intake-1" if record.delivery_status is DeliveryStatus.ACCEPTED else None
    await create_record(_store(), record, intake_token=lease)


def _opening(message_id: str, text: str) -> RouteTurnOpening:
    async def read_queued() -> frozenset[str]:
        return frozenset()

    return RouteTurnOpening(
        session_id=SESSION,
        route_name="line",
        message_id=message_id,
        body=SessionInput(text=text),
        read_queued=read_queued,
        admit_media=admits_no_media,
    )


async def _handed_turn(message_id: str = "m1", *, at_intake: bool = False) -> OpenedRouteTurn:
    """The session's turn on ``message_id``'s message, opened and handed to its kind."""
    await _seeded(_delivered(message_id, time.time(), at_intake=at_intake))
    opened = await opened_route_turn(_opening(message_id, "hi"))
    await opened.hand()
    return opened


def _bound(opened: OpenedRouteTurn) -> BoundInput:
    assert opened.binding is not None
    return BoundInput(opened.binding, opened.input)


async def _ended(line: _Line, opened: OpenedRouteTurn, value: str, reply_ids: list[str]) -> None:
    """The clean end of the turn on ``m1``'s message, as its holder ends it: its updates applied, what they held
    settled."""
    bound = _bound(opened)
    try:
        await bound.apply_updates(fake_app(line.bed.svc), value, input_id=line.input_id)  # type: ignore[arg-type]
    finally:
        if bound.holds_outcome_updates:
            await RouteTurns().settle("m1", reply_ids)


async def _reply(reply_id: str, message_id: str = "m1") -> str:
    """The session's reply ``reply_id`` in its turn on ``message_id``'s message, sent through the route's delivery."""
    await send_session_reply(
        SessionReply(
            reply_id=reply_id,
            route_name="line",
            address=_ADDRESS,
            text=f"text {reply_id}",
            session_id=SESSION,
            turn_message_id=message_id,
        )
    )
    return reply_id


async def _raised_reply(line: _Line, reply_id: str) -> str:
    """The session's reply ``reply_id``, its send raising mid-flight under a holder then lost: the reply stays unsent,
    its status unannounced, and its delivery claim lapses for the next holder's send."""
    line.channel.unreachable = True
    with pytest.raises(RuntimeError, match="unreachable"):
        await _reply(reply_id)
    line.channel.unreachable = False
    key = _store().settings.keyspace.record_key(reply_id)
    token = str(await line.redis.hget(key, "claim")).split(":", 1)[0]
    await line.redis.hset(key, "claim", f"{token}:{time.time() - 1}")
    return reply_id


async def _marked(bed: OutboxBed) -> list[tuple[str | None, int | None]]:
    """``(note, n)`` of the mark of every record of the bed's state, read past the outbox."""
    rows = await execute("SELECT data FROM state_records WHERE state = %s", (bed.state,))
    return [(row[0].get("m", {}).get("note"), row[0].get("m", {}).get("n")) for row in rows]


async def _held(bed: OutboxBed) -> list[str]:
    """The status of every row of the bed's state still held for a reply's outcome."""
    rows = await execute(
        "SELECT status FROM state_outbox WHERE states @> ARRAY[%s]::text[] "
        "AND status IN ('awaiting_outcome', 'parked')",
        (bed.state,),
    )
    return [row[0] for row in rows]


async def _next_turn_reads() -> str:
    """The text the address's next turn is handed: its own behind the mark the state holds."""
    await _seeded(_delivered("m-next", time.time() + 1))
    opened = await opened_route_turn(_opening("m-next", "next"))
    return str(opened.input.text)


async def test_an_update_held_on_outcome_applies_once_with_the_first_status_where_the_turn_sent_several(
    line: _Line,
) -> None:
    line.channel.refuse = {1}
    opened = await _handed_turn()
    replies = [await _reply("r1"), await _reply("r2")]

    await _ended(line, opened, "text r2", replies)

    assert [(await _store().get_record(reply_id)).delivery_status for reply_id in replies] == [  # type: ignore[union-attr]
        DeliveryStatus.PROVISIONAL,
        DeliveryStatus.FAILED,
    ]
    assert await _next_turn_reads() == "answered:provisional|next"
    assert await _marked(line.bed) == [("answered:provisional", 1)]


async def test_an_update_held_on_outcome_applies_with_failed_where_the_reply_failed(line: _Line) -> None:
    line.channel.refuse = {0}
    opened = await _handed_turn()

    await _ended(line, opened, "text r1", [await _reply("r1")])

    assert await _next_turn_reads() == "answered:failed|next"
    assert await _marked(line.bed) == [("answered:failed", 1)]


async def test_an_update_held_on_outcome_applies_at_the_landing_of_a_reply_sent_again_after_the_turn_s_end(
    line: _Line,
) -> None:
    opened = await _handed_turn()
    reply = await _raised_reply(line, "r1")
    await _ended(line, opened, "text r1", [reply])
    held = (await _held(line.bed), await _marked(line.bed))

    await _reply(reply)

    assert held == (["awaiting_outcome"], [])
    assert await _next_turn_reads() == "answered:provisional|next"
    assert await _marked(line.bed) == [("answered:provisional", 1)]


async def test_the_message_s_own_record_landing_silent_between_the_hold_and_the_reply_s_landing_changes_nothing(
    line: _Line,
) -> None:
    opened = await _handed_turn(at_intake=True)
    reply = await _raised_reply(line, "r1")
    await _ended(line, opened, "text r1", [reply])

    assert await _store().complete_record(_delivered("m1", time.time())) == 1
    held = (await _held(line.bed), await _marked(line.bed))
    await _reply(reply)

    assert held == (["parked"], [])
    assert await _next_turn_reads() == "answered:provisional|next"
    assert await _marked(line.bed) == [("answered:provisional", 1)]


async def test_an_update_held_on_outcome_applies_once_under_the_next_holder_where_the_one_that_held_it_is_lost(
    line: _Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = await _handed_turn()
    reply = await _reply("r1")
    load_records = ConversationRecordStore.load_records

    async def lost(self: ConversationRecordStore, message_ids: Any) -> list[ConversationRecord]:
        raise ConnectionError("the holder lost its store")

    monkeypatch.setattr(ConversationRecordStore, "load_records", lost)
    await _ended(line, opened, "text r1", [reply])
    monkeypatch.setattr(ConversationRecordStore, "load_records", load_records)
    held = await _held(line.bed)

    await RouteTurns().settle("m1", [reply])
    await RouteTurns().settle("m1", [reply])

    assert held == ["awaiting_outcome"]
    assert await _next_turn_reads() == "answered:provisional|next"
    assert await _marked(line.bed) == [("answered:provisional", 1)]


async def test_an_update_held_on_outcome_is_dropped_where_the_clean_turn_has_no_text(line: _Line) -> None:
    opened = await _handed_turn()

    await _ended(line, opened, "", [])

    assert await _held(line.bed) == []
    assert await _next_turn_reads() == "none|next"
    assert await _marked(line.bed) == []


async def test_an_update_held_on_outcome_is_dropped_where_the_route_is_deleted_before_its_reply(line: _Line) -> None:
    opened = await _handed_turn()
    route = await line.manager.get_route("line")
    assert route is not None
    await line.manager.delete_route("line")
    reply = await _reply("r1")

    await _ended(line, opened, "text r1", [reply])

    assert await _store().get_record(reply) is None
    assert (await _held(line.bed), await _marked(line.bed)) == ([], [])
    await line.manager.put_route(route)
    assert await _next_turn_reads() == "none|next"


async def test_an_update_held_on_outcome_applies_once_with_the_first_status_where_it_is_held_again_after_its_release(
    line: _Line,
) -> None:
    opened = await _handed_turn()
    reply = await _reply("r1")
    await _ended(line, opened, "text r1", [reply])

    await _ended(line, opened, "text r1", [reply])

    assert await _held(line.bed) == []
    assert await _next_turn_reads() == "answered:provisional|next"
    assert await _marked(line.bed) == [("answered:provisional", 1)]


async def test_an_update_with_no_op_id_applied_again_changes_nothing(line: _Line) -> None:
    opened = await _handed_turn()
    assert opened.binding is not None
    update = StateUpdate(template_jq="mark", adapter=TemplatedText(content='{label: "answered", status: "now"}'))
    binding = InputBinding(
        state_binding=StateBinding(states=[StateAttach(state=line.bed.state, updates=[update])]),
        state_context=opened.binding.state_context,
    )
    bound = BoundInput(binding, opened.input)

    await bound.apply_updates(fake_app(line.bed.svc), "text r1", input_id=line.input_id)  # type: ignore[arg-type]
    await bound.apply_updates(fake_app(line.bed.svc), "text r1", input_id=line.input_id)  # type: ignore[arg-type]

    assert await _next_turn_reads() == "answered:now|next"
    assert await _marked(line.bed) == [("answered:now", 1)]
