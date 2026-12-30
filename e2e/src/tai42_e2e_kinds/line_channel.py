"""The fake channel item whose accounts are lines: a one-way connector, each line connected by its key.

A send whose text holds :data:`~tai42_e2e_fixtures.line_steps.REFUSED_SEND_MARK` is refused as the service refuses the
line's key, the door takes the event that puts a line out of use, and the probe reads the answer the harness left:
each is written on the line's connection. One holding
:data:`~tai42_e2e_fixtures.line_steps.REFUSED_RECIPIENT_MARK` is refused for its recipient, which says nothing of the
line.
"""

from __future__ import annotations

from typing import Any, ClassVar

from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelAddress, ChannelDeliveryError, SendOutcome
from tai42_contract.connectors import ResolvedConnection
from tai42_contract.conversations import channel_door
from tai42_kit.conversations.connection_probe import start_connection_probe

from tai42_e2e_fixtures.account_channel import AccountChannel, AccountPost, DoorAnswer, receive_post
from tai42_e2e_fixtures.line_steps import (
    LINE_CONNECTION_STEPS,
    OUT_OF_USE_EVENT,
    OUT_OF_USE_TEXT,
    RECIPIENT_REFUSAL,
    REFUSED_RECIPIENT_MARK,
    REFUSED_SEND_MARK,
    SEND_REFUSAL,
    probe_refusal,
)
from tai42_e2e_fixtures.probe_record import open_probe_store
from tai42_e2e_kinds.names import LINE_CHANNEL, LINE_CONNECTOR, LINE_DEFAULT_CONNECTION_SETTING


class LineChannel(AccountChannel):
    """The channel of the lines."""

    connector_id: ClassVar[str] = LINE_CONNECTOR
    default_connection_setting: ClassVar[str] = LINE_DEFAULT_CONNECTION_SETTING

    async def _send(
        self, connection: ResolvedConnection, target: ChannelAddress, record: dict[str, Any]
    ) -> SendOutcome:
        if REFUSED_SEND_MARK in record["text"]:
            await tai42_app.connectors.write_error(connection.id, SEND_REFUSAL)
            raise ChannelDeliveryError(SEND_REFUSAL)
        if REFUSED_RECIPIENT_MARK in record["text"]:
            raise ChannelDeliveryError(RECIPIENT_REFUSAL)
        return await super()._send(connection, target, record)


tai42_app.channels.register(LINE_CHANNEL, LineChannel())
tai42_app.connectors.register_connection_steps(LINE_CONNECTOR, LINE_CONNECTION_STEPS)


@tai42_app.lifecycle.on_post_swap
async def start_probe() -> None:
    """Start the probe of the lines' connections for the generation that serves now."""
    start_connection_probe(LINE_CONNECTOR, open_probe_store, probe_refusal)


@tai42_app.http.custom_route(
    "/inbound",
    door=channel_door(LINE_CHANNEL),
    methods=["POST"],
    summary="Take a participant's message, or a line's event, in on the line channel",
    tags=["channels"],
    request_model=AccountPost,
    response_model=DoorAnswer,
    enveloped=False,
)
async def line_inbound(request: Request) -> Response:
    """Run the door's steps over one post; the event that puts the line out of use is written on its connection."""
    return await receive_post(
        request, channel=LINE_CHANNEL, connector_id=LINE_CONNECTOR, out_of_use=(OUT_OF_USE_EVENT, OUT_OF_USE_TEXT)
    )
