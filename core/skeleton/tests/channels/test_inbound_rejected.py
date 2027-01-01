"""The reason-typed inbound-rejection chokepoint ``notify_inbound_rejected``.

The ONE seam a channel calls when it recognises an inbound content but cannot bridge it
as a turn: it sends the participant the one fixed notice for the reason and emits the
``conversations_inbound_rejected`` platform event. The send and the emit are each
best-effort — a channel-``notify`` fault or a hooks-manager fault never turns a handled
rejection into a lost inbound webhook — while an unknown channel raises.
"""

from __future__ import annotations

import pytest
from tai42_contract.channels import ChannelNotification
from tai42_contract.conversations import (
    ChannelConversationRoute,
    ConversationRoute,
    InboundRejectionReason,
    ReplyTexts,
)
from tests._fakes.addressing_channels import FailingNotifyChannel, NotifyRecordingChannel
from tests._fakes.reply_texts import reply_texts_in
from tests._fakes.stated_languages import StatedLanguages
from tests._fakes.target_configs import NoTargetConfigs

from tai42_skeleton.channels import inbound_rejection
from tai42_skeleton.channels.inbound_rejection import INBOUND_REJECTED_EVENT_TOPIC, notify_inbound_rejected
from tai42_skeleton.conversations import cache as conversations_cache
from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.hooks import manager_reach

from .._fakes.hooks_manager import FailingHooksManager, RecordingHooksManager


class _RoutesManager:
    """A conversations manager double serving what the rejection notice reads: its route, on a plain target."""

    durable = True
    target_configs = NoTargetConfigs()
    records = StatedLanguages()

    def __init__(self, routes: list[ConversationRoute]) -> None:
        self.routes = {route.route_name: route for route in routes}

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        return dict(self.routes), 0


class _BrokenRoutesManager:
    durable = True

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        raise RuntimeError("route store down")


def _line(
    reply_texts: ReplyTexts | None = None, our_identity: str = "op-1", locale: str | None = "es"
) -> ChannelConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name="line-a",
        door="channel:fakechan",
        target_kind="agent",
        target_name="assistant",
        runs_as="svc",
        our_identity=our_identity,
        runs_as_fingerprint="fp-1",
        reply_texts=reply_texts,
        locale=locale,
    )


@pytest.fixture(autouse=True)
def route_table(monkeypatch):
    """Serve a route table holding one plain line for ``op-1``; a test swaps in its own routes."""
    manager = _RoutesManager([_line()])
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: manager)
    return manager


async def test_notify_failure_is_swallowed_and_the_event_still_fires(register_channel, monkeypatch):
    channel = register_channel("fakechan", FailingNotifyChannel())
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)

    # Best-effort: the notify fault never propagates out of the chokepoint.
    await notify_inbound_rejected(
        channel_id="fakechan",
        recipient="+15550001111",
        sender_identity="op-1",
        kind="document",
        reason=InboundRejectionReason.TOO_LARGE,
    )

    assert channel.calls == 1
    # The operator event still fires despite the failed participant notice.
    (event,) = hooks.events
    assert event.topic == INBOUND_REJECTED_EVENT_TOPIC
    assert event.payload["reason"] == InboundRejectionReason.TOO_LARGE.value


async def test_emit_failure_is_swallowed_after_the_notice_is_sent(register_channel, monkeypatch):
    channel = register_channel("fakechan", NotifyRecordingChannel())
    hooks = FailingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)

    # Best-effort: the hooks-manager fault never propagates out of the chokepoint.
    await notify_inbound_rejected(
        channel_id="fakechan",
        recipient="+15550001111",
        sender_identity="op-1",
        kind="audio",
        reason=InboundRejectionReason.COULD_NOT_RECEIVE,
    )

    # The participant notice was sent before the emit failed.
    assert channel.notifications == [
        ChannelNotification(
            message="That attachment could not be received.", recipient="+15550001111", sender_identity="op-1"
        )
    ]
    assert hooks.topics == [INBOUND_REJECTED_EVENT_TOPIC]


async def test_unknown_channel_raises_before_any_emit(register_channel, monkeypatch):
    register_channel("fakechan", NotifyRecordingChannel())
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)

    with pytest.raises(KeyError):
        await notify_inbound_rejected(
            channel_id="not-registered",
            recipient="+15550001111",
            sender_identity="op-1",
            kind="image",
            reason=InboundRejectionReason.UNSUPPORTED_TYPE,
        )
    assert hooks.events == []


_ROUTE_WORDS = reply_texts_in(
    "es",
    rejected_unsupported_type="Este tipo de contenido no se admite aquí.",
    rejected_too_large="Ese archivo es demasiado grande.",
    rejected_could_not_receive="No se pudo recibir ese adjunto.",
    rejected_unreadable="No se pudo leer ese mensaje. Envíalo de nuevo.",
    rejected_choice_unavailable="Esa opción ya no está disponible. Escribe tu respuesta como mensaje.",
)


@pytest.mark.parametrize(
    ("reason", "member"),
    [
        (InboundRejectionReason.UNSUPPORTED_TYPE, "rejected_unsupported_type"),
        (InboundRejectionReason.TOO_LARGE, "rejected_too_large"),
        (InboundRejectionReason.COULD_NOT_RECEIVE, "rejected_could_not_receive"),
        (InboundRejectionReason.UNREADABLE, "rejected_unreadable"),
        (InboundRejectionReason.CHOICE_UNAVAILABLE, "rejected_choice_unavailable"),
    ],
)
async def test_each_refusal_notice_draws_the_route_words(register_channel, monkeypatch, route_table, reason, member):
    channel = register_channel("fakechan", NotifyRecordingChannel())
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: RecordingHooksManager())
    # The identity arrives padded; the route is keyed by its canonical form.
    route_table.routes = {"line-a": _line(_ROUTE_WORDS)}

    await notify_inbound_rejected(
        channel_id="fakechan",
        recipient="+15550001111",
        sender_identity="  op-1 ",
        kind="document",
        reason=reason,
    )

    (notification,) = channel.notifications
    assert notification.message == _ROUTE_WORDS.root[member].root["es"]


@pytest.mark.parametrize(
    ("hint", "route_locale", "notice"),
    [
        ("IT-it", "es", "Troppo grande."),
        ("fr", "es", "Demasiado grande."),
        (None, "es", "Demasiado grande."),
        ("fr", None, "That file is too large to accept here."),
        (None, None, "That file is too large to accept here."),
    ],
)
async def test_the_notice_is_in_the_message_s_language_then_the_route_s(
    register_channel, monkeypatch, route_table, hint, route_locale, notice
):
    channel = register_channel("fakechan", NotifyRecordingChannel())
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: RecordingHooksManager())
    texts = ReplyTexts.model_validate({"rejected_too_large": {"it": "Troppo grande.", "es": "Demasiado grande."}})
    route_table.routes = {"line-a": _line(texts, locale=route_locale)}

    await notify_inbound_rejected(
        channel_id="fakechan",
        recipient="+15550001111",
        sender_identity="op-1",
        kind="document",
        reason=InboundRejectionReason.TOO_LARGE,
        locale=hint,
    )

    (notification,) = channel.notifications
    assert notification.message == notice


async def test_a_route_without_the_member_sends_the_built_in_notice(register_channel, monkeypatch, route_table):
    channel = register_channel("fakechan", NotifyRecordingChannel())
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: RecordingHooksManager())
    route_table.routes = {"line-a": _line(reply_texts_in("es", rejected_too_large="Ese archivo es demasiado grande."))}

    await notify_inbound_rejected(
        channel_id="fakechan",
        recipient="+15550001111",
        sender_identity="op-1",
        kind="image",
        reason=InboundRejectionReason.UNSUPPORTED_TYPE,
    )

    (notification,) = channel.notifications
    assert notification.message == "This content type is not supported here."


async def test_an_identity_with_no_route_warns_and_sends_the_built_in_notice(
    register_channel, monkeypatch, route_table, caplog
):
    channel = register_channel("fakechan", NotifyRecordingChannel())
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    route_table.routes = {"line-a": _line(_ROUTE_WORDS, our_identity="op-2")}

    with caplog.at_level("WARNING", logger="tai42_skeleton.channels.inbound_rejection"):
        await notify_inbound_rejected(
            channel_id="fakechan",
            recipient="+15550001111",
            sender_identity="op-1",
            kind="image",
            reason=InboundRejectionReason.TOO_LARGE,
        )

    (notification,) = channel.notifications
    assert notification.message == "That file is too large to accept here."
    assert any("'fakechan'" in record.getMessage() and "op-1" in record.getMessage() for record in caplog.records)
    (event,) = hooks.events
    assert event.payload["reason"] == InboundRejectionReason.TOO_LARGE.value


async def test_a_deployment_without_a_routing_store_warns_and_sends_the_built_in_notice(
    register_channel, monkeypatch, caplog
):
    channel = register_channel("fakechan", NotifyRecordingChannel())
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    manager = InMemoryConversationsManager(ConversationsSettings())
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: manager)

    with caplog.at_level("WARNING", logger="tai42_skeleton.channels.inbound_rejection"):
        await notify_inbound_rejected(
            channel_id="fakechan",
            recipient="+15550001111",
            sender_identity="op-1",
            kind="sticker",
            reason=InboundRejectionReason.UNSUPPORTED_TYPE,
        )

    assert channel.notifications == [
        ChannelNotification(
            message="This content type is not supported here.", recipient="+15550001111", sender_identity="op-1"
        )
    ]
    assert any(
        "no conversation routing store" in record.getMessage() and "'fakechan'" in record.getMessage()
        for record in caplog.records
    )
    (event,) = hooks.events
    assert event.payload["reason"] == InboundRejectionReason.UNSUPPORTED_TYPE.value


async def test_a_route_resolution_fault_propagates_before_any_send(register_channel, monkeypatch):
    channel = register_channel("fakechan", NotifyRecordingChannel())
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: _BrokenRoutesManager())

    with pytest.raises(RuntimeError, match="route store down"):
        await notify_inbound_rejected(
            channel_id="fakechan",
            recipient="+15550001111",
            sender_identity="op-1",
            kind="image",
            reason=InboundRejectionReason.TOO_LARGE,
        )
    assert channel.notifications == []
    assert hooks.events == []


@pytest.mark.parametrize(("identity", "route_name"), [("op-1", "line-a"), ("op-9", None)])
async def test_the_notice_names_the_route_that_serves_the_identity(
    register_channel, monkeypatch, route_table, identity, route_name
):
    register_channel("fakechan", NotifyRecordingChannel())
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", RecordingHooksManager)
    sent = []

    async def _notice(channel, channel_id, notification, *, route_name=None):
        sent.append(route_name)

    monkeypatch.setattr(inbound_rejection, "send_participant_notice", _notice)

    await notify_inbound_rejected(
        channel_id="fakechan",
        recipient="+15550001111",
        sender_identity=identity,
        kind="sticker",
        reason=InboundRejectionReason.UNSUPPORTED_TYPE,
    )

    assert sent == [route_name]
