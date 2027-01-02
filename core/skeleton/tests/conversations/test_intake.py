"""The channel door ``accept``: admission, idempotency, shed, and the structured inbound it stamps."""

from __future__ import annotations

import pytest
from tai42_contract.interactions.models import ConvertedMedia, LocationElement, MediaItem, MediaKind
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import errors as errors_module
from tai42_skeleton.conversations.turn import intake as intake_module

from .conftest import (
    _BASELINE_CHANNEL_PAYLOAD,
    EchoTool,
    FakeChannel,
    FakeManager,
    MemoryTool,
    _accepting_callback,
    _all_record_ids,
    _channel_route,
    _connected,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
    _wire_tool,
    echo,
    serve_tool,
)
from .delivery_harness import pass_delivery_lease
from .pairing_harness import seed_target_config


async def test_accept_channel_happy_path(conversations_env, monkeypatch):
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        " +15550002222 ",
        " +15550002222 ",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert agent.calls == [("hi", "bridge:line:+15550002222")]  # canonical address, reserved thread ns
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "answered"
    assert record.answer == "echo: hi"
    # The channel was texted FROM our_identity TO the client address.
    assert channel.sends[0].sender_identity == "+15550001111"
    assert channel.sends[0].recipient == "+15550002222"
    # Provisional then confirmed on grace expiry; the outbound id is indexed.
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert await _store().resolve_outbound("twilio", "out-1") == message_id


async def test_accept_is_idempotent_on_provider_message_id(conversations_env, monkeypatch):
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)

    first = await intake_module.accept(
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
    second = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi again",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert first == second
    assert len(agent.calls) == 1  # the redelivery started no second turn


async def test_no_matching_route_raises_loudly(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    with pytest.raises(errors_module.ConversationRouteResolutionError):
        await intake_module.accept(
            "twilio",
            "+19999999999",
            "+15550002222",
            "+15550002222",
            "hi",
            "PID9",
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )


async def test_two_routes_claiming_one_channel_identity_is_a_loud_corrupt_table(conversations_env, monkeypatch):
    # Two channel routes bound to the SAME (channel, our_identity) is a corrupt routing table:
    # the resolver refuses to pick one and raises rather than silently routing to either.
    _wire(
        monkeypatch,
        FakeManager(_channel_route("line-a", target_kind="tool"), _channel_route("line-b", target_kind="tool")),
    )
    _wire_tool(monkeypatch, echo)
    with pytest.raises(RuntimeError, match="routing table is inconsistent"):
        await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "hi",
            "PIDX",
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )


async def test_blank_inbound_text_is_refused_before_any_state(conversations_env, monkeypatch):
    from tai42_contract.conversations import BlankInboundTextError

    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    _wire_tool(monkeypatch, echo)

    for blank in ("", "   ", "\t\n"):
        with pytest.raises(BlankInboundTextError):
            await intake_module.accept(
                "twilio",
                "+15550001111",
                "+15550002222",
                "+15550002222",
                blank,
                "PID1",
                medium_message_id=None,
                reply_to_medium_message_id=None,
            )
    await _settle()

    assert (await _store().list_by_status(frozenset(DeliveryStatus))).items == []


async def test_a_blank_accountable_cap_key_is_refused_loudly(conversations_env, monkeypatch):
    # A door that omits the accountable key must fail at the seam, never fall back to
    # sharing one bucket — a blank cap_key raises rather than resolving.
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    _wire_tool(monkeypatch, echo)

    for blank in ("", "   ", "\t\n"):
        with pytest.raises(ValueError, match="non-blank"):
            await intake_module.accept(
                "twilio",
                "+15550001111",
                "+15550002222",
                blank,
                "hi",
                "PID1",
                medium_message_id=None,
                reply_to_medium_message_id=None,
            )
    await _settle()

    assert (await _store().list_by_status(frozenset(DeliveryStatus))).items == []


async def test_two_messages_from_one_address_remember_via_the_thread_id(conversations_env, monkeypatch):
    agent = MemoryTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)

    first = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID-A",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    second = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "two",
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    # Both turns ran on the one reserved thread id, so the agent's per-thread memory
    # saw both messages in order — the continuity the bridge owns.
    assert list(agent.threads) == ["bridge:line:+15550002222"]
    assert agent.threads["bridge:line:+15550002222"] == ["one", "two"]
    second_record = await _store().get_record(second)
    assert second_record is not None
    assert second_record.answer == "one | two"
    assert first != second


async def test_rate_shed_records_the_paid_reply_and_the_silent_drop(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    admitted = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    replied = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "two",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    dropped = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "three",
        "PID3",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    # Only the admitted message bought a turn.
    assert agent.calls == [("one", "bridge:line:+15550002222")]
    assert await store.get_inbound_owner("twilio", "PID1") == admitted

    # The paid slow-down reply is a real record, persisted before its claim and delivered.
    reply = await store.get_record(replied)
    assert reply is not None
    assert reply.answer == built_in_text("slow_down")
    assert reply.delivery_status is DeliveryStatus.DELIVERED
    assert await store.get_inbound_owner("twilio", "PID2") == replied

    # The silent drop sends nothing but still leaves a terminal, auditable record behind
    # its claim — every claim points at an outcome somebody can look up.
    shed = await store.get_record(dropped)
    assert shed is not None
    assert shed.delivery_status is DeliveryStatus.SHED
    assert shed.answer is None
    assert shed.error is not None
    assert await store.get_inbound_owner("twilio", "PID3") == dropped
    assert [n.message for n in channel.sends] == ["echo: one", built_in_text("slow_down")]


async def test_rate_shed_sends_the_route_slow_down_reply_when_set(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    agent = EchoTool()
    channel = FakeChannel()
    spanish = "Vas muy rápido. Espera un momento."
    _wire(
        monkeypatch,
        FakeManager(
            _channel_route(reply_texts=reply_texts_in("es", slow_down=spanish), locale="es", target_kind="tool")
        ),
        channel,
    )
    serve_tool(monkeypatch, agent)
    store = _store()

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    replied = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "two",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    reply = await store.get_record(replied)
    assert reply is not None
    assert reply.answer == spanish
    assert [n.message for n in channel.sends] == ["echo: one", spanish]


async def test_a_blank_provider_message_id_is_refused_with_nothing_written(conversations_env, monkeypatch):
    # A blank id is not a usable idempotency key: every blank id on the channel names the
    # SAME dedupe marker, so the first such message would swallow every later one as its
    # own redelivery. The door refuses loudly before it writes anything.
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)

    for blank in ("", "   "):
        with pytest.raises(ValueError, match="provider_message_id must be a non-blank string"):
            await intake_module.accept(
                "twilio",
                "+15550001111",
                "+15550002222",
                "+15550002222",
                "hi",
                blank,
                medium_message_id=None,
                reply_to_medium_message_id=None,
            )
    await _settle()

    assert agent.calls == []
    assert channel.sends == []
    assert (await _store().list_by_status(frozenset(DeliveryStatus))).items == []


async def test_a_shed_reply_that_loses_its_claim_writes_nothing_deliverable(conversations_env, monkeypatch):
    # The slow-down reply's record and its inbound claim land in one atomic step, so a
    # concurrent attempt that already owns the pair leaves this one with nothing written:
    # no record a sweep could deliver for a message another attempt owns.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    first = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    # The concurrent attempt committed between this one's fast-path read and its create.
    await conversations_env.set(ConversationsSettings().keyspace.dedupe_key("twilio", "PID2"), first)

    async def _no_owner_yet(self, channel_name, provider_message_id):
        return None

    monkeypatch.setattr(ConversationRecordStore, "get_inbound_owner", _no_owner_yet)
    owner = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "two",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    pass_delivery_lease(monkeypatch)
    await delivery_module.sweep_stalled_deliveries()
    await _settle()

    assert owner == first
    assert [n.message for n in channel.sends] == ["echo: one"]
    assert await _all_record_ids(store) == [first]


_FORM = {"name": "Alice", "size": 42}


async def test_accept_with_form_stamps_the_record_and_the_tool_payload(conversations_env, monkeypatch):
    # A channel door hands the turn the participant's structured submission WITH its rendered
    # text: the record stores it beside inbound_text, both read doors publish it, and a
    # tool target's jq payload gains a "form" key the route's start_expr can map.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr="{msg: .message, form: .form}")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Alice\nsize: 42",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form=_FORM,
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"msg": "name: Alice\nsize: 42", "form": _FORM}
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_form == _FORM
    assert record.view()["inbound_form"] == _FORM
    assert record.caller_view()["inbound_form"] == _FORM


async def test_accept_without_form_keeps_the_payload_byte_identical(conversations_env, monkeypatch):
    # A form-less inbound emits NO "form" key at all — an existing start_expr over the
    # whole payload sees exactly the shape it saw before the field existed.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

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

    assert "form" not in tools.calls[0]["arguments"]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_form is None
    assert record.caller_view()["inbound_form"] is None


async def test_accept_form_reaches_an_agent_target_as_text_only(conversations_env, monkeypatch):
    # An agent target sees the RENDERED TEXT only — the structured submission stays on the
    # record (and on a tool payload), never in the agent's user message.
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Alice",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form={"name": "Alice"},
    )
    await _settle()

    assert agent.calls == [("name: Alice", "bridge:line:+15550002222")]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_form == {"name": "Alice"}


async def test_accept_refuses_an_invalid_form_before_any_state(conversations_env, monkeypatch):
    # The defensive transport-bounds check runs at the seam (the params pattern): a
    # non-object form is refused loudly BEFORE any record or claim is written.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "ok")

    with pytest.raises(ValueError, match="form must be a JSON object"):
        await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "hi",
            "PID1",
            medium_message_id=None,
            reply_to_medium_message_id=None,
            form=["nope"],  # pyright: ignore[reportArgumentType] - the list a caller sent is what the intake refuses as a form
        )
    await _settle()

    assert await _store().get_inbound_owner("twilio", "PID1") is None


async def test_shed_records_carry_the_inbound_form(conversations_env, monkeypatch):
    # Both shed shapes stamp the form beside the verbatim text, so a rate-capped
    # submission still reads back complete from the record.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "ok")
    store = _store()

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    shed_with_reply = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Alice",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form={"name": "Alice"},
    )
    await _settle()
    shed_silent = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Bob",
        "PID3",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form={"name": "Bob"},
    )
    await _settle()

    replied = await store.get_record(shed_with_reply)
    assert replied is not None
    assert replied.answer == built_in_text("slow_down")
    assert replied.inbound_form == {"name": "Alice"}
    silent = await store.get_record(shed_silent)
    assert silent is not None
    assert silent.delivery_status is DeliveryStatus.SHED
    assert silent.inbound_form == {"name": "Bob"}


async def test_api_submit_with_form_stamps_the_record_and_the_tool_payload(conversations_env, monkeypatch):
    # The api door twin: ConversationMessage.form threads through submit_api_message with
    # the same record + payload semantics the channel door has.
    route = _tool_api_route(start_expr="{msg: .message, form: .form}")
    _wire(monkeypatch, FakeManager(route))
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    result = await api_door_module.submit_api_message(
        "tool-api", "u-7", "name: Alice", "caller", 2, form={"name": "Alice"}, client_connected=_connected
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"msg": "name: Alice", "form": {"name": "Alice"}}
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.inbound_form == {"name": "Alice"}
    assert record.caller_view()["inbound_form"] == {"name": "Alice"}


@pytest.mark.parametrize(("params", "kept"), [({"ref": "R-7"}, {"ref": "R-7"}), ({}, None), (None, None)])
async def test_accept_keeps_the_message_s_params_on_its_record(conversations_env, monkeypatch, params, kept):
    route = _tool_channel_route(start_expr="{msg: .message}")
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: "ok")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        params=params,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_params == kept
    assert "inbound_params" not in record.caller_view()


async def test_api_submit_keeps_the_message_s_params_on_its_record(conversations_env, monkeypatch):
    route = _tool_api_route(start_expr="{msg: .message}")
    _wire(monkeypatch, FakeManager(route))
    _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    result = await api_door_module.submit_api_message(
        "tool-api", "u-7", "hi", "caller", 2, {"ref": "R-7"}, client_connected=_connected
    )
    await _settle()

    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.inbound_params == {"ref": "R-7"}


_DOC = MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.example/report.pdf", filename="report.pdf")


_LOCATION = LocationElement(latitude=51.5, longitude=-0.12, name="HQ")


async def test_accept_with_attachments_and_location_stamps_record_and_the_tool_payload(conversations_env, monkeypatch):
    # A channel door hands the turn the participant's structured media and shared location WITH the
    # rendered text: the record stores them beside inbound_text, both read doors publish them,
    # and a tool target's payload gains stable "attachments"/"location" keys.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "see attached",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        attachments=[_DOC],
        location=_LOCATION,
    )
    await _settle()

    kwargs = tools.calls[0]["arguments"]
    # The generic turn block rides every tool payload; its id is this turn's record id.
    assert kwargs.pop("turn") == {
        "id": message_id,
        "inbound": {"id": "PID1", "kind": "message", "source": "twilio"},
        "address": "+15550002222",
        "subject": {
            "target_kind": "tool",
            "target_name": "echo-tool",
            "person": None,
            "thread": "bridge:tool-line:+15550002222",
            "locale": None,
        },
        "reply_window": {"state": "none", "closes_at": None},
        "unseen": {"truncated": False, "entries": []},
        "lines": [],
    }
    assert kwargs == {
        **_BASELINE_CHANNEL_PAYLOAD,
        "message": "see attached",
        "attachments": [_DOC.model_dump(mode="json")],
        "location": _LOCATION.model_dump(mode="json"),
    }
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_attachments == [_DOC]
    assert record.inbound_location == _LOCATION
    assert record.caller_view()["inbound_attachments"] == [_DOC.model_dump(mode="json")]
    assert record.caller_view()["inbound_location"] == _LOCATION.model_dump(mode="json")


async def test_accept_takes_a_handed_on_attachment_without_its_conversion(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(start_expr=".")), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    handed = _DOC.model_copy(update={"converted": ConvertedMedia(error="the file is gone")})

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "see attached",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        attachments=[handed],
    )
    await _settle()

    assert tools.calls[0]["arguments"]["attachments"] == [_DOC.model_dump(mode="json")]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_attachments == [_DOC]


async def test_accept_without_attachments_or_location_keeps_payload_byte_identical(conversations_env, monkeypatch):
    # A plain inbound emits NEITHER key — an existing start_expr over the whole payload sees
    # exactly the shape it saw before the fields existed.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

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

    assert "attachments" not in tools.calls[0]["arguments"]
    assert "location" not in tools.calls[0]["arguments"]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_attachments is None
    assert record.inbound_location is None


async def test_accept_attachments_reach_an_agent_target_as_text_only(conversations_env, monkeypatch):
    # An agent target sees the RENDERED TEXT only — the structured media/location stay on the
    # record (and a tool payload), never in the agent's user message.
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "see attached",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        attachments=[_DOC],
    )
    await _settle()

    assert agent.calls == [("see attached", "bridge:line:+15550002222")]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_attachments == [_DOC]


async def test_accept_refuses_invalid_attachments_before_any_state(conversations_env, monkeypatch):
    # The defensive list-level media check runs at the seam (the params pattern): a present-but-
    # empty attachments list is refused loudly BEFORE any record or claim is written.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "ok")

    with pytest.raises(ValueError, match="non-empty list when present"):
        await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "hi",
            "PID1",
            medium_message_id=None,
            reply_to_medium_message_id=None,
            attachments=[],
        )
    await _settle()

    assert await _store().get_inbound_owner("twilio", "PID1") is None


async def test_shed_records_carry_attachments_and_location(conversations_env, monkeypatch):
    # Both shed shapes stamp the structured media/location beside the verbatim text.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "ok")
    store = _store()

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    shed_with_reply = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "two",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        attachments=[_DOC],
    )
    await _settle()
    shed_silent = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "three",
        "PID3",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        location=_LOCATION,
    )
    await _settle()

    replied = await store.get_record(shed_with_reply)
    assert replied is not None
    assert replied.inbound_attachments == [_DOC]
    silent = await store.get_record(shed_silent)
    assert silent is not None
    assert silent.delivery_status is DeliveryStatus.SHED
    assert silent.inbound_location == _LOCATION


async def test_api_submit_with_attachments_and_location(conversations_env, monkeypatch):
    # The api door twin: ConversationMessage.attachments/.location thread through
    # submit_api_message with the same record + payload semantics the channel door has.
    route = _tool_api_route(start_expr="{msg: .message, attachments: .attachments, location: .location}")
    _wire(monkeypatch, FakeManager(route))
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    result = await api_door_module.submit_api_message(
        "tool-api",
        "u-7",
        "see attached",
        "caller",
        2,
        attachments=[_DOC],
        location=_LOCATION,
        client_connected=_connected,
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {
        "msg": "see attached",
        "attachments": [_DOC.model_dump(mode="json")],
        "location": _LOCATION.model_dump(mode="json"),
    }
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.inbound_attachments == [_DOC]
    assert record.inbound_location == _LOCATION


async def test_media_params_surface_on_target_payload(conversations_env, monkeypatch):
    # The opaque media_* parity params a channel bridges alongside a byte-backed attachment reach a
    # tool target's payload UNCHANGED, under the stable "params" key (never merged into the root).
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    media_params = {
        "media_kind": "image",
        "media_id": "/api/interactions/media/" + "A" * 43,
        "media_mime_type": "image/png",
        "media_sha256": "deadbeefcafe",
        "media_size": "1234",
    }
    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "see photo",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        params=media_params,
    )
    await _settle()

    assert tools.calls[0]["arguments"]["params"] == media_params
    record = await _store().get_record(message_id)
    assert record is not None


async def test_accept_with_form_tag_stamps_the_record_and_the_tool_payload(conversations_env, monkeypatch):
    # The caller-set opaque per-send tag rides back WITH the submission: the record stores it
    # beside inbound_form, both read doors publish it, and a tool target's jq payload gains a
    # "form_tag" key the route's start_expr can map.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr="{msg: .message, form: .form, tag: .form_tag}")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Alice",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form=_FORM,
        form_tag="ref-42",
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"msg": "name: Alice", "form": _FORM, "tag": "ref-42"}
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_form_tag == "ref-42"
    assert record.view()["inbound_form_tag"] == "ref-42"
    assert record.caller_view()["inbound_form_tag"] == "ref-42"


async def test_accept_without_form_tag_keeps_the_payload_byte_identical(conversations_env, monkeypatch):
    # A tag-less form submission emits NO "form_tag" key at all.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Alice",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form=_FORM,
    )
    await _settle()

    assert "form_tag" not in tools.calls[0]["arguments"]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_form_tag is None
    assert record.caller_view()["inbound_form_tag"] is None


async def test_accept_form_tag_requires_a_form_before_any_state(conversations_env, monkeypatch):
    # A tag naming a submission that is not there is refused loudly BEFORE any record or claim.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "ok")

    with pytest.raises(ValueError, match="form_tag rides a form submission"):
        await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "hi",
            "PID1",
            medium_message_id=None,
            reply_to_medium_message_id=None,
            form_tag="ref-42",
        )
    await _settle()
    assert await _store().get_inbound_owner("twilio", "PID1") is None


async def test_accept_form_tag_bound_is_enforced_before_any_state(conversations_env, monkeypatch):
    # An out-of-charset tag (a reserved ``:``) is refused at the seam before any state.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "ok")

    with pytest.raises(ValueError, match="form_tag must be 1 to"):
        await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "name: Alice",
            "PID1",
            medium_message_id=None,
            reply_to_medium_message_id=None,
            form=_FORM,
            form_tag="has:colon",
        )
    await _settle()
    assert await _store().get_inbound_owner("twilio", "PID1") is None


async def test_shed_records_carry_the_inbound_form_tag(conversations_env, monkeypatch):
    # Both shed shapes stamp the form tag beside the submission, so a rate-capped tagged
    # submission still reads back complete from the record.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "ok")
    store = _store()

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    shed_with_reply = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Alice",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form={"name": "Alice"},
        form_tag="tag-a",
    )
    await _settle()
    shed_silent = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Bob",
        "PID3",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form={"name": "Bob"},
        form_tag="tag-b",
    )
    await _settle()

    replied = await store.get_record(shed_with_reply)
    assert replied is not None
    assert replied.inbound_form_tag == "tag-a"
    silent = await store.get_record(shed_silent)
    assert silent is not None
    assert silent.delivery_status is DeliveryStatus.SHED
    assert silent.inbound_form_tag == "tag-b"


async def test_api_submit_with_form_tag_stamps_the_record_and_the_tool_payload(conversations_env, monkeypatch):
    # The api door twin: ConversationMessage.form_tag threads through submit_api_message with
    # the same record + payload semantics the channel door has.
    route = _tool_api_route(start_expr="{msg: .message, form: .form, tag: .form_tag}")
    _wire(monkeypatch, FakeManager(route))
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    result = await api_door_module.submit_api_message(
        "tool-api",
        "u-7",
        "name: Alice",
        "caller",
        2,
        form={"name": "Alice"},
        form_tag="ref-42",
        client_connected=_connected,
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"msg": "name: Alice", "form": {"name": "Alice"}, "tag": "ref-42"}
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.inbound_form_tag == "ref-42"
    assert record.caller_view()["inbound_form_tag"] == "ref-42"


@pytest.mark.parametrize("multichannel", [True, False])
async def test_a_message_carrying_a_pairing_code_is_stored_masked_whatever_its_admission(
    conversations_env, monkeypatch, multichannel
):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    seed_target_config(conversations_env, target_name="echo", multichannel=multichannel)
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    _wire_tool(monkeypatch, echo)
    statuses, texts, forms = [], [], []

    for provider_id in ("PID1", "PID2", "PID3"):
        message_id = await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "it is LINK-ABCD1234",
            provider_id,
            medium_message_id=None,
            reply_to_medium_message_id=None,
            form={"code": "LINK-ABCD1234"},
        )
        await _settle()
        record = await _store().get_record(message_id)
        assert record is not None
        assert (record.multichannel, record.pairing) == (multichannel, multichannel)
        statuses.append(record.delivery_status)
        texts.append(record.inbound_text)
        forms.append(record.inbound_form)

    assert statuses == [DeliveryStatus.DELIVERED, DeliveryStatus.DELIVERED, DeliveryStatus.SHED]
    stored = PAIR_CODE_MASK if multichannel else "LINK-ABCD1234"
    assert texts == [f"it is {stored}"] * 3
    assert forms == [{"code": stored}] * 3
