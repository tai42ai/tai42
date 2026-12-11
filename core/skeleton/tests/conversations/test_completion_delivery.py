"""The completion continuation ``conversation_deliver`` (``deliver_agent_completion``): a
resumed agent turn's FINAL answer minted as an already-terminal record keyed by the stable
completion id and handed to the delivery machine — no turn run, no memory append (the resumed
run already recorded the answer in its own checkpoint). It is driven with the generic
contract payload a resuming driver fires (the bound completion context merged with
``{result, completion_id, status}``). A repeated completion id dedupes to one record (the
lease-lapse re-drive is a benign no-op), a blank success answer delivers the client-safe
error reply, and an unresolvable thread raises loudly.

``status`` has exactly one success value; the explicit failure, an UNSTAMPED fire, and an
UNRECOGNIZED value all deliver the uniform client-safe notice, and each of them WARNS naming
the completion id — a resumer/delivery version skew degrades every answer to an error notice
while still returning a delivered record, so that log is its only detection.
"""

from __future__ import annotations

import logging

import pytest
from pydantic import BaseModel
from tai42_contract.conversations import ChannelConversationRoute, ConversationRoute, ReplyTexts
from tai42_contract.interactions import PARK_COMPLETION_SUCCEEDED
from tai42_contract.template import TemplatedText
from tests._helpers import AddressingChannel

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import mode as mode_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import thread_lease as thread_lease_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import CompletionDeliveryError, deliver_agent_completion
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.conversations.turn.completion_delivery import _parked_turn, _rebuilt_turn
from tai42_skeleton.conversations.turn.unseen import read_unseen
from tai42_skeleton.runs.chokepoint import delivery_fire

from .conftest import FakeManager, _settle, create_record
from .fake_record_redis import FakeRecordRedis, make_record_client_ctx


class _EchoInput(BaseModel):
    user_message: TemplatedText | None = None


class FakeChannel(AddressingChannel):
    # A neutral fixture channel declares its OWN outbound split cap through the generic
    # ``max_message_chars`` seam, read off the channel by the conversation-delivery machine.
    max_message_chars = 1600

    def __init__(self) -> None:
        self.sends: list = []

    async def notify(self, notification):
        self.sends.append(notification)
        return self.outcome(notification, [f"out-{len(self.sends)}"])


class _FakeChannels:
    def __init__(self, channel: FakeChannel) -> None:
        self._channel = channel

    def get(self, name: str) -> FakeChannel:
        return self._channel


class _FakeApp:
    def __init__(self, channel: FakeChannel) -> None:
        self.channels = _FakeChannels(channel)


def _channel_route() -> ConversationRoute:
    return ChannelConversationRoute(
        route_name="line",
        door="channel",
        target_kind="agent",
        target_name="echo",
        execution_key="svc",
        channel="twilio",
        our_identity="+15550001111",
        execution_key_fingerprint="fp-1",
    )


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "1")
    caps_module._CAPS_CACHE.clear()
    fake = FakeRecordRedis()
    for module in (records_module, ledger_module, mode_module, thread_lease_module):
        monkeypatch.setattr(module, "client_ctx", make_record_client_ctx(fake))
    fake.seed_route("line")
    return fake


def _store() -> ConversationRecordStore:
    return ConversationRecordStore(ConversationsSettings())


def _wire(monkeypatch, manager: FakeManager, channel: FakeChannel) -> None:
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(delivery_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))


_TURN_LOGGER = "tai42_skeleton.conversations.turn"


def _completion_warnings(caplog, completion_id: str) -> list[str]:
    """Every delivery-tool WARNING naming ``completion_id``. A non-success fire still returns a
    delivered record, so this log is the ONLY signal that a resumer/delivery version skew is
    degrading answers into error notices."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == _TURN_LOGGER and completion_id in record.getMessage()
    ]


async def _fire(
    thread_id: str | None,
    result: object,
    completion_id: str,
    status: str | None = PARK_COMPLETION_SUCCEEDED,
    *,
    message_id: str | None = None,
):
    """Drive the delivery tool exactly as a resuming driver does: inside the platform's delivery-fire
    context (as the ladder sets it), the bound completion context (``{thread_id, inbound_kind,
    target_name}``, a message turn of the line route's agent here, plus the parked turn's
    ``message_id`` when given) merged with the terminal outcome ``{result, completion_id, status}``
    — the generic payload shape the contract pins."""
    context = {} if thread_id is None else {"thread_id": thread_id}
    if message_id is not None:
        context["message_id"] = message_id
    with delivery_fire(completion_id):
        return await deliver_agent_completion(
            **context,
            inbound_kind="message",
            target_name="echo",
            result=result,
            completion_id=completion_id,
            status=status,
        )


async def test_completion_delivers_the_resumed_answer_into_the_thread(env, monkeypatch):
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    out = await _fire("bridge:line:+15550002222", "here is your answer", "cmpl-1")
    await _settle()

    message_id = out["message_id"]
    assert message_id == "cmpl-1"
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.origin == "operator"
    assert record.answer_status == "answered"
    assert record.answer == "here is your answer"
    assert record.inbound_text == ""
    assert record.caller_principal == "system:agent-resume"
    assert record.route_name == "line"
    assert record.client_address == "+15550002222"
    # Delivered from the ROUTE identity to the client address — no turn ran, no append.
    assert channel.sends[0].sender_identity == "+15550001111"
    assert channel.sends[0].recipient == "+15550002222"
    assert channel.sends[0].message == "here is your answer"
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_a_completion_record_carries_the_turn_it_answers(env, monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())

    await _fire("bridge:line:+15550002222", "here is your answer", "cmpl-turn", message_id="t-1")
    await _fire("bridge:line:+15550002222", "here is your answer", "cmpl-free")
    await _settle()

    record = await _store().get_record("cmpl-turn")
    free = await _store().get_record("cmpl-free")
    assert record is not None
    assert free is not None
    assert record.turn_message_id == "t-1"
    assert free.turn_message_id is None


async def test_completion_serializes_a_structured_result(env, monkeypatch):
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    out = await _fire("bridge:line:+15550002222", {"ok": True}, "cmpl-struct")
    await _settle()

    message_id = out["message_id"]
    assert message_id == "cmpl-struct"
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == '{"ok": true}'


async def test_completion_empty_result_delivers_error_reply(env, monkeypatch):
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    out = await _fire("bridge:line:+15550002222", "   ", "cmpl-empty")
    await _settle()

    # A resumed run that produced no text delivers the SAME client-safe error reply text the
    # fresh-turn path delivers for an empty answer — never a silent non-delivery — and the
    # completion record keeps the failure as an ``error`` outcome with its detail.
    assert out == {"message_id": "cmpl-empty"}
    record = await _store().get_record("cmpl-empty")
    assert record is not None
    assert record.answer_status == "error"
    assert record.error == "agent produced an empty answer"
    assert record.answer == "Sorry, something went wrong handling your message. Please try again."
    assert channel.sends[0].message == "Sorry, something went wrong handling your message. Please try again."


async def test_completion_empty_result_uses_the_route_reply_texts_error_when_set(env, monkeypatch):
    # A blank resumed answer delivers the route's own ``reply_texts.error`` when it carries one,
    # not the built-in default (turn.py:1501) — the SAME custom reply a fresh empty turn sends.
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    channel = FakeChannel()
    route = _channel_route().model_copy(update={"reply_texts": ReplyTexts(error=spanish)})
    _wire(monkeypatch, FakeManager(route), channel)

    out = await _fire("bridge:line:+15550002222", "   ", "cmpl-empty-es")
    await _settle()

    assert out == {"message_id": "cmpl-empty-es"}
    record = await _store().get_record("cmpl-empty-es")
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == spanish
    assert channel.sends[0].message == spanish


async def test_completion_success_with_no_result_is_the_empty_answer(env, monkeypatch):
    # A success fire carrying NO result at all is the run's empty value, mapped as the live turn maps
    # it: the empty-answer failure and the client-safe notice — never the serialized word "null".
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    with delivery_fire("cmpl-no-result"):
        out = await deliver_agent_completion(
            thread_id="bridge:line:+15550002222",
            inbound_kind="message",
            target_name="echo",
            completion_id="cmpl-no-result",
            status=PARK_COMPLETION_SUCCEEDED,
        )
    await _settle()

    assert out == {"message_id": "cmpl-no-result"}
    record = await _store().get_record("cmpl-no-result")
    assert record is not None
    assert record.answer_status == "error"
    assert record.error == "agent produced an empty answer"
    assert record.answer == outcome_module._ERROR_ANSWER_TEXT
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_completion_dedupes_on_repeated_completion_id(env, monkeypatch):
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    first = await _fire("bridge:line:+15550002222", "the answer", "cmpl-dupe")
    await _settle()
    # A lease-lapse re-drive fires the completion a SECOND time under the same stable id: the
    # durable record already committed, so it is a benign no-op — no second record, no second send.
    second = await _fire("bridge:line:+15550002222", "the answer", "cmpl-dupe")
    await _settle()

    assert first == {"message_id": "cmpl-dupe"}
    assert second == {"message_id": "cmpl-dupe"}
    assert len(channel.sends) == 1


async def test_completion_redelivery_without_an_address_is_the_benign_no_op(env, monkeypatch, caplog):
    # The idempotency read sits ABOVE the address guard: a re-drive whose second fire lost its
    # bound address is still a redelivery of a COMMITTED record, so it takes the benign
    # already-delivered path rather than being reported as a permanently unroutable drop.
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    first = await _fire("bridge:line:+15550002222", "the answer", "cmpl-addressless-dupe")
    await _settle()
    with caplog.at_level(logging.ERROR, logger=_TURN_LOGGER):
        second = await _fire(None, "the answer", "cmpl-addressless-dupe")
    await _settle()

    assert first == {"message_id": "cmpl-addressless-dupe"}
    assert second == {"message_id": "cmpl-addressless-dupe"}
    assert len(channel.sends) == 1
    assert not [r for r in caplog.records if r.levelno == logging.ERROR and r.name == _TURN_LOGGER]


async def test_completion_non_success_delivers_the_uniform_error_notice(env, monkeypatch, caplog):
    # A non-success terminal (failed/stopped/aborted resume) delivers the uniform client-safe
    # notice — never the raw internal detail the result carries, never silence.
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire("bridge:line:+15550002222", {"detail": "boom: internal stack"}, "cmpl-fail", status="failed")
    await _settle()

    # An EXPLICIT failure is announced too: a fleet whose resumes are all failing must be
    # visible, and this record's client-safe notice is indistinguishable from a degraded one.
    warnings = _completion_warnings(caplog, "cmpl-fail")
    assert len(warnings) == 1
    assert "'failed'" in warnings[0]
    assert out == {"message_id": "cmpl-fail"}
    record = await _store().get_record("cmpl-fail")
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert "boom: internal stack" in record.error
    assert record.answer == outcome_module._ERROR_ANSWER_TEXT
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]
    # The internal detail never reaches the client.
    assert "boom" not in record.answer


async def test_completion_non_success_uses_the_route_reply_texts_error_when_set(env, monkeypatch):
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    channel = FakeChannel()
    route = _channel_route().model_copy(update={"reply_texts": ReplyTexts(error=spanish)})
    _wire(monkeypatch, FakeManager(route), channel)

    out = await _fire("bridge:line:+15550002222", "the raw terminal", "cmpl-fail-es", status="failed")
    await _settle()

    assert out == {"message_id": "cmpl-fail-es"}
    record = await _store().get_record("cmpl-fail-es")
    assert record is not None
    assert record.answer == spanish
    assert [n.message for n in channel.sends] == [spanish]


async def test_completion_unstamped_fire_delivers_the_notice_and_warns(env, monkeypatch, caplog):
    # FAIL-SAFE: an unstamped fire (no status at all — a resumer predating the status field)
    # delivers the client-safe notice and NEVER pushes an unmapped payload through the success
    # path as if it had succeeded. Pairing a new skeleton with an old agents plugin degrades
    # EVERY answer to an error notice, and the fire still returns a delivered record — so the
    # WARNING naming the completion id and the unstamped shape is the only detection there is.
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER), delivery_fire("cmpl-unstamped"):
        out = await deliver_agent_completion(
            thread_id="bridge:line:+15550002222",
            inbound_kind="message",
            target_name="echo",
            result="would-deliver-if-success",
            completion_id="cmpl-unstamped",
        )
    await _settle()

    assert out == {"message_id": "cmpl-unstamped"}
    record = await _store().get_record("cmpl-unstamped")
    assert record is not None
    assert record.answer == outcome_module._ERROR_ANSWER_TEXT
    warnings = _completion_warnings(caplog, "cmpl-unstamped")
    assert len(warnings) == 1
    assert "NO status" in warnings[0]


async def test_completion_unrecognized_status_delivers_the_notice_and_warns(env, monkeypatch, caplog):
    # A status outside the contract vocabulary is non-success, exactly like the unstamped fire:
    # a value this tool cannot read must never be delivered as though it were the answer. It is
    # the same invisible version skew, so it warns and names the value that arrived.
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire("bridge:line:+15550002222", "would-deliver-if-success", "cmpl-weird", status="weird")
    await _settle()

    assert out == {"message_id": "cmpl-weird"}
    record = await _store().get_record("cmpl-weird")
    assert record is not None
    assert record.answer == outcome_module._ERROR_ANSWER_TEXT
    warnings = _completion_warnings(caplog, "cmpl-weird")
    assert len(warnings) == 1
    assert "'weird'" in warnings[0]


async def test_completion_success_delivers_the_answer_and_warns_nothing(env, monkeypatch, caplog):
    # The counterpart pin: the ONE recognized success status delivers the result and is silent,
    # so the warning above discriminates a degraded fire from a healthy one.
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire("bridge:line:+15550002222", "the answer", "cmpl-ok", status=PARK_COMPLETION_SUCCEEDED)
    await _settle()

    assert out == {"message_id": "cmpl-ok"}
    record = await _store().get_record("cmpl-ok")
    assert record is not None
    assert record.answer == "the answer"
    assert _completion_warnings(caplog, "cmpl-ok") == []


async def test_completion_without_a_bound_thread_is_a_logged_no_op(env, monkeypatch, caplog):
    # A fire whose completion binding carried NO address: nothing reverses a completion id to a
    # thread, so it is a LOGGED no-op — never a TypeError the resumer would retry forever on a
    # permanently unroutable fire.
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.ERROR, logger=_TURN_LOGGER):
        out = await _fire(None, "the orphaned answer", "cmpl-no-thread")
        # A BLANK address is the same non-address, guarded on falsiness exactly as the
        # completion-id guard is — never a thread id the reversal would then reject.
        with delivery_fire("cmpl-blank-thread"):
            blank = await deliver_agent_completion(
                thread_id="",
                inbound_kind="message",
                target_name="echo",
                result="also orphaned",
                completion_id="cmpl-blank-thread",
            )
    await _settle()

    assert out == {"message_id": None}
    assert blank == {"message_id": None}
    assert await _store().get_record("cmpl-no-thread") is None
    assert await _store().get_record("cmpl-blank-thread") is None
    assert channel.sends == []
    assert any("cmpl-no-thread" in record.getMessage() for record in caplog.records)
    assert any("cmpl-blank-thread" in record.getMessage() for record in caplog.records)


async def test_completion_without_a_completion_id_raises(env, monkeypatch):
    # The idempotency id is the exactly-once key; a fire without one is a malformed payload, not
    # something to deliver under a guessed id. With no id the delivery-authorisation guard refuses
    # the fire before any mint.
    from tai42_contract.interactions import ParkDeliveryUnauthorizedError

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)

    with pytest.raises(ParkDeliveryUnauthorizedError):
        await deliver_agent_completion(
            thread_id="bridge:line:+15550002222", inbound_kind="message", target_name="echo", result="hi"
        )
    assert channel.sends == []


async def test_completion_unresolvable_thread_raises(env, monkeypatch):
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    # A non-bridge thread cannot be reversed to a route + address.
    with pytest.raises(CompletionDeliveryError, match="not a reserved bridge thread"):
        await _fire("not-a-bridge-thread", "hi", "cmpl-bad-1")
    # A route-keyed thread whose route no longer exists.
    with pytest.raises(CompletionDeliveryError, match="no longer exists"):
        await _fire("bridge:gone:+15550002222", "hi", "cmpl-bad-2")
    # A bridge thread outside the grammar (an empty address).
    with pytest.raises(CompletionDeliveryError, match="not a route-keyed bridge thread"):
        await _fire("bridge:line:", "hi", "cmpl-bad-3")
    assert channel.sends == []


# -- the rebuilt ``$turn`` block's ``unseen`` -----------------------------------------------

_THREAD = "bridge:line:+15550002222"
_T = 1_700_000_000.0


def _thread_record(message_id: str, at: float, **fields: object) -> ConversationRecord:
    """A record of the line route's thread with the client at ``at``; ``fields`` set its origin and outcome."""
    base: dict[str, object] = {
        "message_id": message_id,
        "route_name": "line",
        "door": "channel",
        "thread_id": _THREAD,
        "client_address": "+15550002222",
        "channel": "twilio",
        "our_identity": "+15550001111",
        "origin": "client",
        "inbound_text": f"text {message_id}",
        "created_at": at,
        "updated_at": at,
    }
    return ConversationRecord(**(base | fields))  # type: ignore[arg-type]


async def _seed_thread(*records: ConversationRecord) -> None:
    store = _store()
    for record in records:
        # A pending intake record is created holding its intake lease, as the door creates it.
        lease = "intake-1" if record.delivery_status is DeliveryStatus.ACCEPTED else None
        await create_record(store, record, intake_token=lease)


def _parked(message_id: str, at: float, **fields: object) -> ConversationRecord:
    """A participant turn the line route's target ran and parked: a silent outcome on the channel door."""
    turn: dict[str, object] = {
        "target_action": "started",
        "target_kind": "agent",
        "target_name": "echo",
        "delivery_status": DeliveryStatus.SILENT,
    }
    return _thread_record(message_id, at, **(turn | fields))


async def _rebuilt_unseen(monkeypatch, originating_id: str) -> dict[str, object]:
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))
    parked = await _parked_turn(originating_id)
    turn = await _rebuilt_turn(
        parked, route, target=("agent", "echo"), delivery_route=route, client_address="+15550002222"
    )
    assert turn is not None
    unseen = turn["unseen"]
    assert isinstance(unseen, dict)
    return unseen


async def test_rebuilt_turn_unseen_holds_the_lines_since_the_parked_turn(env, monkeypatch):
    await _seed_thread(
        _thread_record(
            "c0",
            _T,
            target_action="started",
            answer_status="answered",
            answer="answer c0",
            delivery_status=DeliveryStatus.DELIVERED,
        ),
        _parked("parked", _T + 1),
        _thread_record(
            "op-1",
            _T + 2,
            origin="operator",
            operator_send=True,
            caller_principal="operator-1",
            inbound_text="",
            answer_status="answered",
            answer="an operator line",
            delivery_status=DeliveryStatus.DELIVERED,
        ),
        _thread_record(
            "failed",
            _T + 3,
            target_action="started",
            answer_status="error",
            answer="Sorry, something went wrong.",
            error="internal detail",
            delivery_status=DeliveryStatus.DELIVERED,
        ),
    )

    unseen = await _rebuilt_unseen(monkeypatch, "parked")

    # The parked originating turn is the target's own and ends the read: the turn completed before
    # it is not listed, the lines the participant read since it are, oldest first.
    assert unseen["truncated"] is False
    entries = unseen["entries"]
    assert isinstance(entries, list)
    assert [entry["id"] for entry in entries] == ["op-1", "failed"]
    assert entries[0]["origin"] == "operator"
    assert entries[0]["outcome"]["answer"] == "an operator line"
    assert entries[1]["outcome"]["status"] == "error"
    assert entries[1]["outcome"]["answer"] == "Sorry, something went wrong."
    assert "internal detail" not in repr(entries)


async def test_rebuilt_turn_unseen_leaves_out_a_queued_message_newer_than_the_parked_turn(env, monkeypatch):
    await _seed_thread(
        _parked("parked", _T),
        _thread_record(
            "op-1",
            _T + 1,
            origin="operator",
            operator_send=True,
            caller_principal="operator-1",
            inbound_text="",
            answer_status="answered",
            answer="an operator line",
            delivery_status=DeliveryStatus.DELIVERED,
        ),
        _thread_record("queued", _T + 2, target_action=None, delivery_status=DeliveryStatus.ACCEPTED),
    )

    unseen = await _rebuilt_unseen(monkeypatch, "parked")

    # A message accepted after the parked turn and still pending awaits its own turn.
    entries = unseen["entries"]
    assert isinstance(entries, list)
    assert [entry["id"] for entry in entries] == ["op-1"]


async def test_a_late_completion_carries_the_parked_turn_target_and_no_pending_list(env, monkeypatch):
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    await _seed_thread(
        _thread_record(
            "c0",
            _T,
            target_action="started",
            target_kind="agent",
            target_name="echo",
            answer_status="error",
            answer="Sorry, something went wrong.",
            delivery_status=DeliveryStatus.DELIVERED,
        ),
        _parked("parked", _T + 1),
        _thread_record(
            "op-1",
            _T + 2,
            origin="operator",
            operator_send=True,
            caller_principal="operator-1",
            inbound_text="",
            answer_status="answered",
            answer="an operator line",
            delivery_status=DeliveryStatus.DELIVERED,
        ),
    )

    await _fire(_THREAD, "here is your answer", "cmpl-late", message_id="parked")
    await _settle()

    record = await _store().get_record("cmpl-late")
    assert record is not None
    assert (record.target_kind, record.target_name, record.target_action, record.unseen_pending) == (
        "agent",
        "echo",
        None,
        None,
    )
    after_all = (record.created_at + 1, "")
    own = await read_unseen("line", _THREAD, target=("agent", "echo"), skip=frozenset(), after=after_all)
    other = await read_unseen("line", _THREAD, target=("agent", "prior"), skip=frozenset(), after=after_all)
    # The late reply is the target's own output; what landed after the parked turn is still owed.
    assert [entry.message_id for entry in own.records] == ["op-1"]
    assert [entry.message_id for entry in other.records] == ["c0", "parked", "op-1", "cmpl-late"]


async def test_a_late_completion_whose_parked_record_expired_still_carries_its_target(env, monkeypatch):
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    # The parked turn's own record aged out of retention; only the target's turn before it remains.
    await _seed_thread(
        _thread_record(
            "c0",
            _T,
            target_action="started",
            target_kind="agent",
            target_name="echo",
            answer_status="answered",
            answer="answer c0",
            delivery_status=DeliveryStatus.DELIVERED,
        ),
    )

    await _fire(_THREAD, "here is your answer", "cmpl-expired", message_id="expired")
    await _settle()

    record = await _store().get_record("cmpl-expired")
    assert record is not None
    assert (record.target_kind, record.target_name) == ("agent", "echo")
    after_all = (record.created_at + 1, "")
    own = await read_unseen("line", _THREAD, target=("agent", "echo"), skip=frozenset(), after=after_all)
    # The late reply is the target's own output, whether or not the parked turn's record is still held.
    assert [entry.message_id for entry in own.records] == []
