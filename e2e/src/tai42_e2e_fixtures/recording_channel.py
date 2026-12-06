"""Two channels that record every send, delivery and settle they are handed, and take a message in at their door.

Imported via a manifest ``channel_modules`` entry; on import it registers :data:`RECORDING_CHANNEL`, which delivers
forms, and :data:`RECORDING_PLAIN_CHANNEL`, which delivers none, as a channel plugin does, and the inbound route of each
at :data:`RECORDING_INBOUND_PATH` under the channel's door. A test posts a participant's message there and reads back,
per recipient address, what the channel was handed (:func:`recording_key`): a ``notify`` (its message), a ``deliver``
(the question's id, text, format, schema, callback and deadline), a ``settle`` (the question's id, recipient, deadline
and end). A delivery to a recipient address holding :data:`REFUSES_FORMS_MARK` is refused with a ``ChannelInputError``
where it carries a form, and every delivery to one holding :data:`REFUSES_DELIVERIES_MARK`; a refused delivery is
recorded with ``refused`` set before it raises. Every send succeeds at once, each with one message id of its own.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import (
    ChannelDelivery,
    ChannelInputError,
    ChannelNotification,
    ChannelSettlement,
    SendOutcome,
)
from tai42_contract.conversations import channel_door

from tai42_e2e_fixtures.probe_record import push_probe_record
from tai42_e2e_fixtures.recording_channel_names import (
    RECORDING_CHANNEL,
    RECORDING_INBOUND_PATH,
    RECORDING_PLAIN_CHANNEL,
    REFUSES_DELIVERIES_MARK,
    REFUSES_FORMS_MARK,
    recording_key,
)
from tai42_e2e_fixtures.stub_addressing import StubAddressing


class InboundMessage(BaseModel):
    """A participant's message the channel's door takes in: from ``client_address`` to ``our_identity``."""

    model_config = ConfigDict(extra="forbid")

    our_identity: str
    client_address: str
    text: str
    message_id: str


class _RecordingChannel(StubAddressing):
    """A channel recording each act it is handed per recipient address; it reaches no medium."""

    supports_form_delivery: bool

    def __init__(self, *, supports_form_delivery: bool) -> None:
        self.supports_form_delivery = supports_form_delivery

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        outcome = self._outcome(notification, [uuid4().hex])
        await push_probe_record(recording_key(outcome.address), {"act": "notify", "message": notification.message})
        return outcome

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        outcome = self._outcome(delivery, [uuid4().hex])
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
        address = self.resolve_address(settlement.recipient, None).address
        record = {
            "act": "settle",
            "interaction_id": settlement.interaction_id,
            "recipient": settlement.recipient,
            "timeout_at": settlement.timeout_at.isoformat(),
            "end": settlement.end,
        }
        await push_probe_record(recording_key(address), record)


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
        )
        return Response(status_code=204)


for _name, _forms in ((RECORDING_CHANNEL, True), (RECORDING_PLAIN_CHANNEL, False)):
    tai42_app.channels.register(_name, _RecordingChannel(supports_form_delivery=_forms))
    _register_inbound(_name)


__all__ = ["InboundMessage"]
