"""The resumed tool-outcome delivery tool and the completion-context binding a parked turn makes."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from tai42_contract.conversations import TargetConversationConfig
from tai42_contract.interactions import PARK_COMPLETION_FAILED, PARK_COMPLETION_SUCCEEDED
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations.completion_target import DELIVER_TOOL_COMPLETION_NAME, CompletionTarget
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import completion_delivery as completion_module
from tai42_skeleton.conversations.turn import errors as errors_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.runs.chokepoint import delivery_fire
from tai42_skeleton.states.context import current_state_context

from .conftest import (
    _TURN_LOGGER,
    FakeChannel,
    FakeManager,
    _completion_warnings,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    create_record,
    standing_person,
)


async def _fire_tool(**kw):
    """Fire ``deliver_tool_completion`` inside the platform's delivery-fire context, as the ladder does.

    The real delivery ladder wraps every address-tool fire in ``delivery_fire(completion_id)``; a
    test firing the tool directly reproduces that so the tool's delivery-authorisation guard passes. A
    missing/blank id is fired WITHOUT a context (the ladder never fires an id-less completion), so the
    guard refuses it.
    """
    kw.setdefault("route_name", "tool-line")
    kw.setdefault("client_address", "+15550002222")
    kw.setdefault("inbound_kind", "message")
    kw.setdefault("target_name", "echo-tool")
    cid = kw.get("completion_id")
    if not isinstance(cid, str) or not cid:
        return await completion_module.deliver_tool_completion(**kw)
    with delivery_fire(cid):
        return await completion_module.deliver_tool_completion(**kw)


async def test_tool_route_park_binds_completion_and_delivers_via_reply_expr(conversations_env, monkeypatch):
    # A conversation route to a GENERIC parking tool binds the generic tool-route
    # completion (naming the route and the participant as the opaque delivery address) around the dispatch and
    # parks silently; when the tool's own resumer later fires deliver_tool_completion with the
    # terminal outcome, the route's reply_expr maps it and it is delivered back into the thread,
    # idempotent on completion_id.
    from tai42_contract.interactions import SuspendedInteraction
    from tai42_contract.tools import get_park_completion

    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)

    bound: list = []

    def _park(kw):
        bound.append((get_park_completion(), current_state_context()))
        return SuspendedInteraction(interaction_id="i-async")

    _wire_tool(monkeypatch, _park)

    message_id = await intake_module.accept(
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

    # The dispatch parked silently; the completion was bound naming deliver_tool_completion, and the
    # parking run's door context carries this turn's thread.
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert channel.sends == []
    assert len(bound) == 1
    address, park_context = bound[0]
    assert address.tool == DELIVER_TOOL_COMPLETION_NAME
    assert park_context is not None
    thread_id = park_context.thread
    assert thread_id == "bridge:tool-line:+15550002222"
    # The participant's address says who the run answers. The ORIGINATING route is pinned into the
    # completion context so the resumed outcome maps through THIS route's
    # reply_expr, not the route a linked person last wrote from; who sent the
    # turn rides beside it, so a failed resume knows whether a line is owed, and the tool it ran, the
    # target the minted outcome carries.
    assert address.context == {
        "route_name": "tool-line",
        "client_address": "+15550002222",
        "message_id": message_id,
        "inbound_kind": "message",
        "target_name": "echo-tool",
    }

    # The resumer drives to a clean terminal out of band and fires the completion; reply_expr
    # maps the terminal outcome and it is delivered back into the thread.
    out = await _fire_tool(
        thread_id=thread_id,
        completion_id="c1",
        result={"result": {"reply": "the deferred answer"}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()
    assert out == {"message_id": "c1"}
    delivered = await _store().get_record("c1")
    assert delivered is not None
    assert delivered.answer == "the deferred answer"
    assert delivered.delivery_status is DeliveryStatus.DELIVERED
    assert "the deferred answer" in [n.message for n in channel.sends]

    # Idempotent: a redelivered fire under the same completion_id delivers nothing new.
    sends_before = len(channel.sends)
    out2 = await _fire_tool(
        thread_id=thread_id,
        completion_id="c1",
        result={"result": {"reply": "SECOND"}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()
    assert out2 == {"message_id": "c1"}
    assert len(channel.sends) == sends_before


@pytest.mark.parametrize("inbound_kind", ["message", "event"])
async def test_a_resumed_result_that_maps_to_no_reply_leaves_none_of_its_content_in_the_log(
    conversations_env, monkeypatch, caplog, inbound_kind
):
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".")), FakeChannel())
    secret = "PRIVATE-zulu"

    with caplog.at_level(logging.DEBUG):
        await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            completion_id="c1",
            inbound_kind=inbound_kind,
            result=[{"message": "hello", "note": secret}],
            status=PARK_COMPLETION_SUCCEEDED,
        )
        await _settle()

    record = await _store().get_record("c1")
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert secret in record.error
    # The formatted log, tracebacks included.
    assert secret not in caplog.text
    mapping, *unsent = [logged.getMessage() for logged in caplog.records if logged.levelno == logging.ERROR]
    assert mapping == (
        "conversations: mapping the run's result to a reply for route 'tool-line' failed with _ReplyArrayError; "
        "the result had shape: type=list len=1 first=dict"
    )
    assert unsent == (
        []
        if inbound_kind == "message"
        else [
            "conversations: the event turn c1 on route 'tool-line' failed and owes the participant no line; "
            "nothing is sent to them and the record carries the error: reply_failed"
        ]
    )


async def test_deliver_tool_completion_non_success_delivers_error_notice(conversations_env, monkeypatch, caplog):
    # A non-success terminal (the route carries no error mapping) delivers the uniform
    # client-safe notice — the DELIVERY route's ``reply_texts.error`` when set, never the raw
    # internal detail, never a silent drop. The participant-facing notice resolves through the
    # delivery route (where the record is filed and the participant is conversing), NOT the pinned
    # originating route — so an originating route carrying a DIFFERENT reply_texts.error does
    # not win here (pinning the deliberate choice at turn.py:1608).
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    other = "This originating-route text must NOT win."
    channel = FakeChannel()
    route = _tool_channel_route(
        reply_expr=".result.reply // null", reply_texts=reply_texts_in("es", error=spanish), locale="es"
    )
    origin = _tool_channel_route(
        route_name="tool-origin", reply_expr=".x", reply_texts=reply_texts_in("es", error=other), locale="es"
    )
    _wire(monkeypatch, FakeManager(route, origin), channel)

    async def _last_wrote_from_the_line(route_name, client_address):
        return CompletionTarget(route, client_address)

    monkeypatch.setattr(completion_module, "resolve_completion_target", _last_wrote_from_the_line)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            completion_id="e1",
            result={"detail": "internal"},
            status=PARK_COMPLETION_FAILED,
            route_name="tool-origin",
        )
    await _settle()
    assert out == {"message_id": "e1"}
    rec = await _store().get_record("e1")
    assert rec is not None
    # The delivery route's custom text wins over the originating route's.
    assert rec.answer == spanish
    assert [n.message for n in channel.sends] == [spanish]
    # An EXPLICIT failure is announced: this record is indistinguishable from a degraded one,
    # so a fleet whose resumes are all failing must still be visible in the log.
    warnings = _completion_warnings(caplog, "e1")
    assert len(warnings) == 1
    assert "'failed'" in warnings[0]


async def test_deliver_tool_completion_unmappable_success_delivers_error_notice(conversations_env, monkeypatch):
    # A success terminal the route's reply_expr cannot map is delivered as the client-safe
    # notice rather than crashing the resumer or dropping the outcome.
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    channel = FakeChannel()
    # a non-string/non-null emit raises; the delivery route carries the custom notice.
    route = _tool_channel_route(
        reply_expr=".result.reply", reply_texts=reply_texts_in("es", error=spanish), locale="es"
    )
    _wire(monkeypatch, FakeManager(route), channel)

    out = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="u1",
        result={"result": {"reply": {"not": "a string"}}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()
    assert out == {"message_id": "u1"}
    rec = await _store().get_record("u1")
    assert rec is not None
    # The delivery route's custom notice, not the built-in default.
    assert rec.answer == spanish


async def test_a_late_result_that_is_no_reply_on_a_route_with_no_reply_expr_says_what_to_set(
    conversations_env, monkeypatch
):
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    out = await _fire_tool(
        result=["hello", {"type": "image", "data": "eA==", "mimeType": "image/png"}],
        status=PARK_COMPLETION_SUCCEEDED,
        thread_id="bridge:tool-line:+15550002222",
        completion_id="tc-no-reply",
    )
    await _settle()
    assert out == {"message_id": "tc-no-reply"}
    record = await _store().get_record("tc-no-reply")
    assert record is not None
    assert record.error is not None
    assert (
        "the tool's result is not a reply: element 1 is not a message part; "
        "set a reply_expr on the route that builds the reply"
    ) in record.error


async def test_deliver_tool_completion_silent_reply_delivers_nothing(conversations_env, monkeypatch):
    # A success whose reply_expr maps to null is a designed silent outcome: nothing delivered,
    # and a terminal silent record anchors it — the landing the turn's held outcome writes settle on.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)

    out = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="s1",
        result={"result": {}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()
    assert out == {"message_id": "s1"}
    record = await _store().get_record("s1")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.reply_pending is False
    assert channel.sends == []


async def test_deliver_tool_completion_without_a_completion_id_raises(conversations_env, monkeypatch):
    # The idempotency id is the exactly-once key. A key-less (or blank-id) fire is never a
    # legitimate ladder fire — nothing authorized it — so the delivery-authorisation guard refuses
    # it before any mint, never delivering under a guessed id.
    from tai42_contract.interactions import ParkDeliveryUnauthorizedError

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), channel)

    for missing in (None, ""):
        with pytest.raises(ParkDeliveryUnauthorizedError):
            await _fire_tool(
                thread_id="bridge:tool-line:+15550002222",
                completion_id=missing,
                result={"result": {"reply": "hi"}},
                status=PARK_COMPLETION_SUCCEEDED,
            )
    await _settle()
    assert channel.sends == []


async def test_deliver_tool_completion_without_an_address_is_a_logged_no_op(conversations_env, monkeypatch, caplog):
    # A fire whose completion binding carried NO address: nothing reverses a completion id to a
    # participant, so it is a LOGGED drop — never the retriable CompletionDeliveryError, which would
    # buy an unending retry storm against a fire no attempt can ever land.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), channel)

    with caplog.at_level(logging.ERROR, logger=_TURN_LOGGER):
        out = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            client_address=None,
            completion_id="orphan-1",
            result={"result": {"reply": "the orphaned outcome"}},
            status=PARK_COMPLETION_SUCCEEDED,
        )
        blank = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            client_address="",
            completion_id="orphan-2",
            result={"result": {"reply": "also orphaned"}},
            status=PARK_COMPLETION_SUCCEEDED,
        )
    await _settle()

    assert out == {"message_id": None}
    assert blank == {"message_id": None}
    assert await _store().get_record("orphan-1") is None
    assert await _store().get_record("orphan-2") is None
    assert channel.sends == []
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR and r.name == _TURN_LOGGER]
    assert any("orphan-1" in message for message in errors)
    assert any("orphan-2" in message for message in errors)


async def test_deliver_tool_completion_omitted_status_delivers_notice_and_warns(conversations_env, monkeypatch, caplog):
    # FAIL-SAFE: an omitted status takes this tool's PUBLISHED default (FAILED), so it delivers
    # the client-safe notice and NEVER pushes an unmapped payload through reply_expr as if it had
    # succeeded. The fire still returns a delivered record, so pairing a new skeleton with an old
    # resumer degrades EVERY outcome to a notice — the WARNING is the only detection there is.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            completion_id="d1",
            result={"result": {"reply": "would-map-if-success"}},
        )
    await _settle()
    assert out == {"message_id": "d1"}
    rec = await _store().get_record("d1")
    assert rec is not None
    # Delivered the notice, NOT the reply_expr-mapped success text.
    assert rec.answer == built_in_text("error")
    warnings = _completion_warnings(caplog, "d1")
    assert len(warnings) == 1
    assert "'failed'" in warnings[0]


async def test_deliver_tool_completion_explicit_none_status_warns_as_unstamped(conversations_env, monkeypatch, caplog):
    # A resumer that puts ``status: None`` ON THE WIRE is an unstamped fire, and is reported as
    # one — the shape is distinguishable from a terminal that genuinely failed, which is what
    # makes the log usable for telling a version skew apart from a failing fleet.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            completion_id="n1",
            result={"result": {"reply": "would-map-if-success"}},
            status=None,
        )
    await _settle()
    assert out == {"message_id": "n1"}
    rec = await _store().get_record("n1")
    assert rec is not None
    assert rec.answer == built_in_text("error")
    warnings = _completion_warnings(caplog, "n1")
    assert len(warnings) == 1
    assert "NO status" in warnings[0]


async def test_deliver_tool_completion_unrecognized_status_delivers_notice_and_warns(
    conversations_env, monkeypatch, caplog
):
    # A status outside the contract vocabulary is non-success, exactly like the unstamped fire:
    # a value this tool cannot read must never be mapped as though it were the success terminal.
    # Same invisible version skew, so it warns and names the value that arrived.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            completion_id="w1",
            result={"result": {"reply": "would-map-if-success"}},
            status="weird",
        )
    await _settle()
    assert out == {"message_id": "w1"}
    rec = await _store().get_record("w1")
    assert rec is not None
    assert rec.answer == built_in_text("error")
    warnings = _completion_warnings(caplog, "w1")
    assert len(warnings) == 1
    assert "'weird'" in warnings[0]


async def test_deliver_tool_completion_success_maps_the_reply_and_warns_nothing(conversations_env, monkeypatch, caplog):
    # The counterpart pin: the ONE recognized success status maps through reply_expr and is
    # silent, so the warnings above discriminate a degraded fire from a healthy one.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            completion_id="ok1",
            result={"result": {"reply": "the deferred answer"}},
            status=PARK_COMPLETION_SUCCEEDED,
        )
    await _settle()
    assert out == {"message_id": "ok1"}
    rec = await _store().get_record("ok1")
    assert rec is not None
    assert rec.answer == "the deferred answer"
    assert _completion_warnings(caplog, "ok1") == []


async def test_deliver_tool_completion_maps_via_the_pinned_originating_route(conversations_env, monkeypatch):
    # A park started under route A; the linked person then wrote from route B, so
    # resolve_completion_target answers route B (where they last wrote). The
    # completion must still map the terminal through the ORIGINATING route A's reply_expr — not
    # route B's, which would map the SAME result wrongly. Delivery still lands on route B's
    # address (where the person is), but the mapped text comes from A.
    channel = FakeChannel()
    route_a = _tool_channel_route(route_name="tool-a", reply_expr=".a.text")
    route_b = _tool_channel_route(route_name="tool-b", our_identity="+15550009999", reply_expr=".b.text")
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)
    conversations_env.seed_person(standing_person("PID1", "tool-a", "tool-b"))

    # Simulate the linked person having last written from route B: their reply goes to B.
    async def _resolve_to_b(route_name, client_address):
        return CompletionTarget(route_b, "+15550002222")

    monkeypatch.setattr(completion_module, "resolve_completion_target", _resolve_to_b)

    out = await _fire_tool(
        thread_id="bridge:@person:PID1",
        completion_id="p1",
        result={"a": {"text": "via-A"}, "b": {"text": "via-B"}},
        status=PARK_COMPLETION_SUCCEEDED,
        route_name="tool-a",
    )
    await _settle()
    assert out == {"message_id": "p1"}
    rec = await _store().get_record("p1")
    assert rec is not None
    # Mapped through route A's reply_expr (the originating route), NOT route B's.
    assert rec.answer == "via-A"
    # Delivered where the person last wrote (route B's address).
    assert rec.route_name == "tool-b"


async def test_deliver_tool_completion_raises_on_vanished_originating_route(conversations_env, monkeypatch):
    # The pinned originating route no longer exists (deleted between park and resume): raise
    # loudly so the resumer retries rather than mapping through the wrong route.
    channel = FakeChannel()
    route = _tool_channel_route(route_name="tool-live", reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)

    with pytest.raises(errors_module.CompletionDeliveryError):
        await _fire_tool(
            thread_id="bridge:tool-live:+15550002222",
            completion_id="v1",
            result={"result": {"reply": "x"}},
            status=PARK_COMPLETION_SUCCEEDED,
            route_name="tool-gone",
        )


async def test_completion_tools_refuse_outside_the_delivery_fire(conversations_env, monkeypatch):
    # an address tool delivers ONLY inside the platform's delivery-fire context for its own
    # completion. Named at the run-tool door or the MCP edge (no ambient fire), the tool refuses a
    # well-formed fire before any record read or mint; from the ladder's context the tool delivers.
    from tai42_contract.interactions import ParkDeliveryUnauthorizedError

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), channel)

    with pytest.raises(ParkDeliveryUnauthorizedError):
        await completion_module.deliver_tool_completion(
            thread_id="bridge:tool-line:+15550002222",
            route_name="tool-line",
            client_address="+15550002222",
            completion_id="c-unauth",
            result={"result": {"reply": "hi"}},
            status=PARK_COMPLETION_SUCCEEDED,
            inbound_kind="message",
            target_name="echo-tool",
        )
    assert channel.sends == []

    out = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="c-ok",
        result={"result": {"reply": "delivered once"}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()
    assert out == {"message_id": "c-ok"}
    assert [n.message for n in channel.sends] == ["delivered once"]


async def test_deliver_tool_completion_reply_reads_turn_rebuilt_from_the_intake_record(conversations_env, monkeypatch):
    # the late path rebuilds ``$turn`` from the originating intake record the completion
    # binding's ``message_id`` names, so a resumed reply reads ``$turn`` symmetric to a live turn;
    # a record that has aged out reads ``$turn`` as null.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr='$turn.id // "no-turn"')
    _wire(monkeypatch, FakeManager(route), channel)
    intake = record_module._new_record(
        route=route,
        message_id="intake-1",
        thread_id="bridge:tool-line:+15550002222",
        client_address="+15550002222",
        caller_principal=None,
        provider_message_id="PID1",
        inbound_text="hi",
        delivery_status=DeliveryStatus.SILENT,
        # The parked turn ran against the route's target.
        target_action="started",
        target_kind=route.target_kind,
        target_name=route.target_name,
    )
    await create_record(_store(), intake)

    out = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="c-turn",
        result={"x": 1},
        status=PARK_COMPLETION_SUCCEEDED,
        message_id="intake-1",
    )
    await _settle()
    assert out == {"message_id": "c-turn"}
    delivered = await _store().get_record("c-turn")
    assert delivered is not None
    assert delivered.answer == "intake-1"

    # A gone (absent) record → ``$turn`` is null → the reply's own fallback.
    out2 = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="c-gone",
        result={"x": 1},
        status=PARK_COMPLETION_SUCCEEDED,
        message_id="does-not-exist",
    )
    await _settle()
    assert out2 == {"message_id": "c-gone"}
    gone = await _store().get_record("c-gone")
    assert gone is not None
    assert gone.answer == "no-turn"


async def _never_resolved(route_name: str, client_address: str) -> Any:
    raise AssertionError(f"a withdrawn terminal must not place {client_address!r} on {route_name!r}")


async def test_deliver_completion_withdrawn_delivers_nothing_and_warns_nothing(conversations_env, monkeypatch, caplog):
    # A run the platform took down on purpose has no outcome and nothing to say to the person:
    # the tool reads no record, places no participant, and mints, sends or announces nothing.
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), channel)
    monkeypatch.setattr(completion_module, "resolve_completion_target", _never_resolved)

    with caplog.at_level(logging.WARNING, logger=_TURN_LOGGER):
        out = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            completion_id="wd1",
            result={"tai42:run_killed": "cancelled"},
            status=PARK_COMPLETION_WITHDRAWN,
        )
        # A redelivered fire of the same terminal returns the same nothing.
        again = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            completion_id="wd1",
            result={"tai42:run_killed": "cancelled"},
            status=PARK_COMPLETION_WITHDRAWN,
        )
    await _settle()
    assert out == again == {"message_id": None}
    assert await _store().get_record("wd1") is None
    assert channel.sends == []
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_deliver_completion_withdrawn_is_refused_outside_the_delivery_fire(conversations_env, monkeypatch):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN, ParkDeliveryUnauthorizedError

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), channel)

    with pytest.raises(ParkDeliveryUnauthorizedError):
        await completion_module.deliver_tool_completion(
            thread_id="bridge:tool-line:+15550002222",
            route_name="tool-line",
            client_address="+15550002222",
            completion_id="wd-unauth",
            status=PARK_COMPLETION_WITHDRAWN,
            inbound_kind="message",
            target_name="echo-tool",
        )
    assert channel.sends == []


async def test_withdrawn_anchors_no_record_so_the_runs_later_real_terminal_is_delivered(conversations_env, monkeypatch):
    # A run that continues after a kill inside its own chain re-parks under the same completion id:
    # the kill's ``withdrawn`` fire anchors nothing, so the run's later real terminal still lands.
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), channel)

    first = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222", completion_id="wr1", status=PARK_COMPLETION_WITHDRAWN
    )
    later = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="wr1",
        result={"result": {"reply": "the real answer"}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()
    assert first == {"message_id": None}
    assert later == {"message_id": "wr1"}
    rec = await _store().get_record("wr1")
    assert rec is not None
    assert [n.message for n in channel.sends] == ["the real answer"]


async def test_tool_completion_mints_the_resumed_outcome_as_a_completion_record(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), channel)

    out = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="cmpl-1",
        result={"result": {"reply": "here is your answer"}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()

    assert out == {"message_id": "cmpl-1"}
    record = await _store().get_record("cmpl-1")
    assert record is not None
    assert record.origin == "operator"
    assert record.answer_status == "answered"
    assert record.answer == "here is your answer"
    assert record.inbound_text == ""
    assert record.caller_principal == completion_module._COMPLETION_PRINCIPAL
    assert record.route_name == "tool-line"
    assert record.client_address == "+15550002222"
    # Delivered from the ROUTE identity to the client address — no turn ran.
    assert channel.sends[0].sender_identity == "+15550001111"
    assert channel.sends[0].recipient == "+15550002222"
    assert channel.sends[0].message == "here is your answer"
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_tool_completion_redelivery_without_an_address_is_the_benign_no_op(
    conversations_env, monkeypatch, caplog
):
    # The idempotency read sits ABOVE the address guard: a re-drive whose second fire lost its
    # bound address is still a redelivery of a COMMITTED record, so it takes the benign
    # already-delivered path rather than being reported as a permanently unroutable drop.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), channel)

    first = await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="cmpl-addressless-dupe",
        result={"result": {"reply": "the answer"}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()
    with caplog.at_level(logging.ERROR, logger=_TURN_LOGGER):
        second = await _fire_tool(
            thread_id="bridge:tool-line:+15550002222",
            client_address=None,
            completion_id="cmpl-addressless-dupe",
            result={"result": {"reply": "the answer"}},
            status=PARK_COMPLETION_SUCCEEDED,
        )
    await _settle()

    assert first == {"message_id": "cmpl-addressless-dupe"}
    assert second == {"message_id": "cmpl-addressless-dupe"}
    assert len(channel.sends) == 1
    assert not [r for r in caplog.records if r.levelno == logging.ERROR and r.name == _TURN_LOGGER]


async def test_a_tool_completion_whose_parked_record_expired_still_carries_its_target(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)

    # The parked turn's own record aged out of retention: nothing is stored under its id.
    await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="c-expired",
        result={"result": {"reply": "the deferred answer"}},
        status=PARK_COMPLETION_SUCCEEDED,
        route_name="tool-line",
        message_id="expired",
    )
    await _settle()

    record = await _store().get_record("c-expired")
    assert record is not None
    assert record.answer == "the deferred answer"
    assert (record.target_kind, record.target_name) == ("tool", "echo-tool")


@pytest.mark.parametrize("multichannel", [True, False])
async def test_a_late_reply_is_stored_masked_where_its_target_is_multichannel(
    conversations_env, monkeypatch, multichannel
):
    conversations_env.seed_target_config(
        TargetConversationConfig(target_kind="tool", target_name="echo-tool", multichannel=multichannel)
    )
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply // null")), FakeChannel())
    reply = "send LINK-ABCD2345 from your other chat"

    await _fire_tool(
        thread_id="bridge:tool-line:+15550002222",
        completion_id="c-code",
        result={"result": {"reply": reply}},
        status=PARK_COMPLETION_SUCCEEDED,
    )
    await _settle()

    record = await _store().get_record("c-code")
    assert record is not None
    assert record.multichannel is multichannel
    assert record.answer == (reply.replace("ABCD2345", "********") if multichannel else reply)
    assert record.answer_payload().answer == reply
