"""Two channels that record every send, delivery, settle and reaction they are handed, and take a message in at a door.

Imported via a manifest ``channel_modules`` entry; on import it registers :data:`RECORDING_CHANNEL`, which delivers
forms and takes message reactions, and :data:`RECORDING_PLAIN_CHANNEL`, which does neither, as a channel plugin does,
and the inbound route of each at :data:`RECORDING_INBOUND_PATH` under the channel's door. A test posts a participant's
message there and reads back, per recipient address, what the channel was handed (:func:`recording_key`): a ``notify``
(its message), a ``deliver`` (the question's id, text, format, schema, callback and deadline), a ``settle`` (the
question's id, recipient, deadline and end), a ``react`` (the identity it goes from, the medium's id of the message and
the emoji). A delivery to a recipient address holding :data:`REFUSES_FORMS_MARK` is refused with a
``ChannelInputError`` where it carries a form, and every delivery to one holding :data:`REFUSES_DELIVERIES_MARK`; a
notice to one holding :data:`REFUSES_NOTICES_MARK` is refused with a ``ChannelDeliveryError``; a reaction whose emoji is
:data:`REFUSED_EMOJI` is refused with a ``ChannelInputError``. A refused act is recorded with ``refused`` set before it
raises. The first notice to one holding :data:`OUTWAITS_FIRST_NOTICE_MARK` is recorded and never answered, so the
platform's send bound ends it. Every other send succeeds at once, each with one message id of its own.
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import (
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelInputError,
    ChannelNotification,
    ChannelSettlement,
    MessageReaction,
    SendOutcome,
)
from tai42_contract.conversations import channel_door
from tai42_contract.interactions import MediaItem

from tai42_e2e_fixtures.probe_record import push_probe_record, read_probe_records
from tai42_e2e_fixtures.recording_channel_names import (
    OUTWAITS_FIRST_NOTICE_MARK,
    RECORDING_CHANNEL,
    RECORDING_INBOUND_PATH,
    RECORDING_PLAIN_CHANNEL,
    REFUSED_EMOJI,
    REFUSES_DELIVERIES_MARK,
    REFUSES_FORMS_MARK,
    REFUSES_NOTICES_MARK,
    recording_key,
)
from tai42_e2e_fixtures.stub_addressing import StubAddressing


class InboundMessage(BaseModel):
    """A participant's message the channel's door takes in: from ``client_address`` to ``our_identity``, its files
    ``attachments``."""

    model_config = ConfigDict(extra="forbid")

    our_identity: str
    client_address: str
    text: str
    message_id: str
    attachments: list[MediaItem] | None = None


class _RecordingChannel(StubAddressing):
    """A channel recording each act it is handed per recipient address; it reaches no medium."""

    max_message_chars: ClassVar[int] = 8000
    supports_form_delivery: bool
    supports_message_reactions: bool

    def __init__(self, *, supports_form_delivery: bool, supports_message_reactions: bool) -> None:
        self.supports_form_delivery = supports_form_delivery
        self.supports_message_reactions = supports_message_reactions

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        outcome = await self._outcome(notification, [uuid4().hex])
        refused = REFUSES_NOTICES_MARK in outcome.address
        record = {"act": "notify", "message": notification.message, "refused": refused}
        key = recording_key(outcome.address)
        await push_probe_record(key, record)
        if refused:
            raise ChannelDeliveryError(f"recipient {outcome.address} takes no notice")
        if OUTWAITS_FIRST_NOTICE_MARK in outcome.address and await _notices(key) == 1:
            await asyncio.get_running_loop().create_future()
        return outcome

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        outcome = await self._outcome(delivery, [uuid4().hex])
        refused = REFUSES_DELIVERIES_MARK in outcome.address or (
            REFUSES_FORMS_MARK in outcome.address and delivery.answer_format == "form"
        )
        record: dict[str, Any] = {
            "act": "deliver",
            "interaction_id": delivery.interaction_id,
            "question": delivery.question,
            "answer_format": delivery.answer_format,
            "schema": delivery.schema,
            "callback_url": delivery.callback_url,
            "timeout_at": delivery.timeout_at.isoformat(),
            "refused": refused,
        }
        await push_probe_record(recording_key(outcome.address), record)
        if refused:
            raise ChannelInputError(f"recipient {outcome.address} takes no {delivery.answer_format} delivery")
        return outcome

    async def settle(self, settlement: ChannelSettlement) -> None:
        address = (await self.resolve_address(settlement.recipient, None)).address
        record = {
            "act": "settle",
            "interaction_id": settlement.interaction_id,
            "recipient": settlement.recipient,
            "timeout_at": settlement.timeout_at.isoformat(),
            "end": settlement.end,
        }
        await push_probe_record(recording_key(address), record)

    async def react_to_message(self, reaction: MessageReaction) -> None:
        refused = reaction.emoji == REFUSED_EMOJI
        record = {
            "act": "react",
            "sender_identity": reaction.sender_identity,
            "medium_message_id": reaction.medium_message_id,
            "emoji": reaction.emoji,
            "refused": refused,
        }
        await push_probe_record(recording_key(reaction.recipient), record)
        if refused:
            raise ChannelInputError(f"no emoji {reaction.emoji!r} on this channel")


async def _notices(key: str) -> int:
    """How many notices are recorded under ``key``."""
    return sum(1 for record in await read_probe_records(key) if record["act"] == "notify")


def _register_inbound(channel: str) -> None:
    """Register ``channel``'s inbound route: the posted message accepted on the channel's route of its identity."""

    @tai42_app.http.custom_route(
        RECORDING_INBOUND_PATH.format(channel=channel),
        door=channel_door(channel),
        methods=["POST"],
        summary=f"Take a participant's message in on the {channel} channel",
        tags=["channels"],
        response_model=None,
        request_model=InboundMessage,
        authed=False,
        no_body_reason="the message is taken in: 204, no body",
    )
    async def inbound(request: Request) -> Response:
        message = InboundMessage.model_validate(await request.json())
        await tai42_app.conversations.accept(
            channel=channel,
            our_identity=message.our_identity,
            client_address=message.client_address,
            cap_key=message.client_address,
            text=message.text,
            provider_message_id=message.message_id,
            medium_message_id=message.message_id,
            reply_to_medium_message_id=None,
            attachments=message.attachments,
        )
        return Response(status_code=204)


for _name, _rich in ((RECORDING_CHANNEL, True), (RECORDING_PLAIN_CHANNEL, False)):
    tai42_app.channels.register(
        _name, _RecordingChannel(supports_form_delivery=_rich, supports_message_reactions=_rich)
    )
    _register_inbound(_name)


__all__ = ["InboundMessage"]
