"""The ``app.conversations`` facet as a channel adapter sees it.

A medium adapter reaches the bridge only through ``tai42_app.conversations``, which must
satisfy the contract's :class:`AppConversations` Protocol and forward calls through to
the app's core with the arguments intact.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.app.facets import AppConversations
from tai42_contract.channels import ChannelNotification, MessageReactionIn
from tai42_contract.conversations import (
    ChannelConversationRoute,
    ConversationRoute,
    DeliveryReceipt,
    InboundRejectionReason,
)
from tests._fakes.addressing_channels import NotifyRecordingChannel
from tests._fakes.stated_languages import StatedLanguages
from tests._fakes.target_configs import NoTargetConfigs

from tai42_skeleton.app.conversations_facet import ConversationsFacet
from tai42_skeleton.channels.inbound_rejection import INBOUND_REJECTED_EVENT_TOPIC
from tai42_skeleton.conversations import cache as conversations_cache
from tai42_skeleton.conversations.turn import event_door
from tai42_skeleton.hooks import cache as hooks_cache

from .._fakes.hooks_manager import RecordingHooksManager


class _FakeApp:
    """Stands in for ``TaiMCP`` — records what the facet forwards to the core."""

    def __init__(self) -> None:
        self.accepted: list[tuple] = []
        self.reactions: list[tuple] = []
        self.receipts: list[tuple] = []
        self.rejections: list[SimpleNamespace] = []

    async def _conversation_accept(
        self,
        channel,
        our_identity,
        client_address,
        cap_key,
        text,
        provider_message_id,
        medium_message_id,
        reply_to_medium_message_id,
        params=None,
        form=None,
        attachments=None,
        location=None,
        locale=None,
        form_tag=None,
    ) -> str:
        self.accepted.append(
            (
                channel,
                our_identity,
                client_address,
                cap_key,
                text,
                provider_message_id,
                medium_message_id,
                reply_to_medium_message_id,
                params,
                form,
                form_tag,
            )
        )
        return "mid-1"

    async def _conversation_accept_reaction(self, channel, our_identity, client_address, cap_key, reaction) -> None:
        self.reactions.append((channel, our_identity, client_address, cap_key, reaction))

    async def _conversation_record_delivery_status(self, channel, provider_message_id, status, *, errors) -> None:
        self.receipts.append((channel, provider_message_id, status, errors))

    async def _conversation_notify_inbound_rejected(
        self, *, channel_id, recipient, sender_identity, kind, reason, locale
    ) -> None:
        self.rejections.append(
            SimpleNamespace(
                channel_id=channel_id,
                recipient=recipient,
                sender_identity=sender_identity,
                kind=kind,
                reason=reason,
                locale=locale,
            )
        )


def test_the_facet_satisfies_the_contract_protocol():
    # A channel adapter type-checks against the contract Protocol alone; the runtime
    # conformance check stands in for that here.
    facet = ConversationsFacet(_FakeApp())  # type: ignore[arg-type]
    assert isinstance(facet, AppConversations)


async def test_channel_side_accept_forwards_to_the_core():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    message_id = await facet.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    assert message_id == "mid-1"
    # params, form and form_tag default to None and forward through the facet hop.
    assert app.accepted == [
        ("twilio", "+15550001111", "+15550002222", "+15550002222", "hi", "PID1", None, None, None, None, None)
    ]


async def test_channel_side_accept_forwards_the_quoted_message_id_through_the_facet_hop():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    await facet.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "about that",
        "PID1",
        medium_message_id="M-2",
        reply_to_medium_message_id="M-1",
    )
    assert app.accepted == [
        ("twilio", "+15550001111", "+15550002222", "+15550002222", "about that", "PID1", "M-2", "M-1", None, None, None)
    ]


async def test_channel_side_accept_forwards_params_through_the_facet_hop():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    params = {"token": "abc-123"}
    await facet.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        params=params,
    )
    assert app.accepted == [
        ("twilio", "+15550001111", "+15550002222", "+15550002222", "hi", "PID1", None, None, params, None, None)
    ]


async def test_channel_side_accept_forwards_form_through_the_facet_hop():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    form = {"name": "Alice"}
    await facet.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Alice",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form=form,
    )
    assert app.accepted == [
        ("twilio", "+15550001111", "+15550002222", "+15550002222", "name: Alice", "PID1", None, None, None, form, None)
    ]


async def test_channel_side_accept_forwards_form_tag_through_the_facet_hop():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    form = {"name": "Alice"}
    await facet.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "name: Alice",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form=form,
        form_tag="ref-42",
    )
    assert app.accepted == [
        (
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "name: Alice",
            "PID1",
            None,
            None,
            None,
            form,
            "ref-42",
        )
    ]


async def test_channel_side_accept_reaction_forwards_to_the_core():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    reaction = MessageReactionIn(
        event_id="R-1", emoji="👍", removed=False, participant="alice", medium_message_id="M-1"
    )
    await facet.accept_reaction("twilio", "+15550001111", "+15550002222", "bucket-1", reaction)
    assert app.reactions == [("twilio", "+15550001111", "+15550002222", "bucket-1", reaction)]


@pytest.mark.usefixtures("process_app_bound")
async def test_accept_reaction_runs_from_the_facet_to_the_reaction_door(monkeypatch):
    calls: list[tuple] = []

    async def _door(*args) -> None:
        calls.append(args)

    monkeypatch.setattr(event_door, "accept_reaction", _door)
    reaction = MessageReactionIn(
        event_id="R-1", emoji="👍", removed=False, participant="alice", medium_message_id="M-1"
    )
    await tai42_app.conversations.accept_reaction("twilio", "+15550001111", "+15550002222", "bucket-1", reaction)
    assert calls == [("twilio", "+15550001111", "+15550002222", "bucket-1", reaction)]


async def test_channel_side_record_delivery_status_forwards_to_the_core():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    await facet.record_delivery_status("twilio", "out-9", DeliveryReceipt.FAILED)
    assert app.receipts == [("twilio", "out-9", DeliveryReceipt.FAILED, None)]


async def test_channel_side_accept_forwards_the_medium_message_id_through_the_facet_hop():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    await facet.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id="SM-medium-1",
        reply_to_medium_message_id=None,
    )
    assert app.accepted == [
        ("twilio", "+15550001111", "+15550002222", "+15550002222", "hi", "PID1", "SM-medium-1", None, None, None, None)
    ]


async def test_channel_side_record_delivery_status_forwards_the_provider_errors():
    app = _FakeApp()
    facet: AppConversations = ConversationsFacet(app)  # type: ignore[arg-type]
    errors = [{"code": 30008, "title": "Unknown error"}]
    await facet.record_delivery_status("twilio", "out-9", DeliveryReceipt.FAILED, errors=errors)
    assert app.receipts == [("twilio", "out-9", DeliveryReceipt.FAILED, errors)]


async def test_channel_side_notify_inbound_rejected_forwards_to_the_core():
    app_stub = _FakeApp()
    facet: AppConversations = ConversationsFacet(app_stub)  # type: ignore[arg-type]
    await facet.notify_inbound_rejected(
        channel_id="twilio",
        recipient="+15550002222",
        sender_identity="+15550001111",
        kind="image",
        reason=InboundRejectionReason.UNSUPPORTED_TYPE,
        locale="it",
    )
    (rejection,) = app_stub.rejections
    assert rejection.channel_id == "twilio"
    assert rejection.recipient == "+15550002222"
    assert rejection.sender_identity == "+15550001111"
    assert rejection.kind == "image"
    assert rejection.reason is InboundRejectionReason.UNSUPPORTED_TYPE
    assert rejection.locale == "it"


def test_a_non_conforming_object_is_not_the_protocol():
    # Non-vacuous: the Protocol actually discriminates — a bare object is not it.
    assert not isinstance(object(), AppConversations)


@pytest.mark.parametrize(
    "method", ["accept", "accept_reaction", "record_delivery_status", "notify_inbound_rejected", "send_recorded"]
)
def test_the_facet_exposes_exactly_the_channel_surface(method):
    facet = ConversationsFacet(_FakeApp())  # type: ignore[arg-type]
    assert callable(getattr(facet, method))


class _RoutesManager:
    """A conversations manager double serving one plain channel line for ``op-1`` on ``fakechan``."""

    durable = True
    target_configs = NoTargetConfigs()
    records = StatedLanguages()

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        line = ChannelConversationRoute(
            owner="svc",
            route_name="line-a",
            door="channel:fakechan",
            target_kind="agent",
            target_name="assistant",
            runs_as="svc",
            our_identity="op-1",
            runs_as_fingerprint="fp-1",
        )
        return {line.route_name: line}, 0


@pytest.fixture
def rejection_wired(monkeypatch, register_channel):
    """Bind the real app, register a recording participant channel, serve the route table the
    notice resolves and capture the platform-event seam, so a call through
    ``tai42_app.conversations`` runs the whole facet -> forwarder -> chokepoint path for real."""
    channel = register_channel("fakechan", NotifyRecordingChannel())
    hooks = RecordingHooksManager()
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: hooks)
    routes = _RoutesManager()
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: routes)
    return SimpleNamespace(channel=channel, events=hooks.events)


_REASON_COPY = [
    (InboundRejectionReason.UNSUPPORTED_TYPE, "This content type is not supported here."),
    (InboundRejectionReason.TOO_LARGE, "That file is too large to accept here."),
    (InboundRejectionReason.COULD_NOT_RECEIVE, "That attachment could not be received."),
    (InboundRejectionReason.UNREADABLE, "That message could not be read. Please send it again."),
    (
        InboundRejectionReason.CHOICE_UNAVAILABLE,
        "That choice is no longer available. Please type your reply as a message.",
    ),
]


def test_every_reason_has_a_case_in_the_reason_copy_table():
    assert {reason for reason, _ in _REASON_COPY} == set(InboundRejectionReason)


@pytest.mark.parametrize(("reason", "copy"), _REASON_COPY)
async def test_notify_inbound_rejected_replies_with_the_reason_copy(rejection_wired, reason, copy):
    await tai42_app.conversations.notify_inbound_rejected(
        channel_id="fakechan",
        recipient="+15550001111",
        sender_identity="op-1",
        kind="image",
        reason=reason,
    )

    # (a) the participant gets the ONE fixed notice for the reason, from the ask's identity.
    assert rejection_wired.channel.notifications == [
        ChannelNotification(message=copy, recipient="+15550001111", sender_identity="op-1")
    ]

    # (b) the platform event fires EXACTLY ONCE on the distinct topic, carrying the generic
    # kind + reason (never the participant reply text).
    (event,) = rejection_wired.events
    assert event.topic == INBOUND_REJECTED_EVENT_TOPIC == "conversations_inbound_rejected"
    assert event.payload == {
        "channel": "fakechan",
        "client_address": "+15550001111",
        "kind": "image",
        "reason": reason.value,
    }


async def test_notify_inbound_rejected_raises_on_an_unknown_channel(rejection_wired):
    # A missing channel raises the same way a missing route does on the accept path — never a
    # silently dropped notice.
    with pytest.raises(KeyError):
        await tai42_app.conversations.notify_inbound_rejected(
            channel_id="not-registered",
            recipient="+15550001111",
            sender_identity="op-1",
            kind="image",
            reason=InboundRejectionReason.UNSUPPORTED_TYPE,
        )
    assert rejection_wired.events == []
