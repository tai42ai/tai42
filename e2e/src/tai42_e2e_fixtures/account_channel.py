"""What the fake channels whose accounts are connections share: the channel, its door and what a test reads of both.

A send records what it handed to the medium under :func:`sends_key`; every read the channel makes of a connection is
recorded under :func:`reads_key`, so a test counts what an act costs. The door runs a channel door's eight steps and
answers the one the post ended at (:class:`DoorAnswer`). Importing this registers nothing.
"""

from __future__ import annotations

import hmac
import os
from typing import Any, ClassVar, Final, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import (
    ChannelAddress,
    ChannelAddressError,
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelNotification,
    ChannelSettlement,
    Correlation,
    InboundAnswerOutcome,
    InboundBridge,
    SendOutcome,
)
from tai42_contract.connectors import ConnectionRefusal, ResolvedConnection
from tai42_contract.interactions import CALLBACK_LINK_FORMATS
from tai42_kit.conversations.inbound_claim import (
    DeliveryInFlightError,
    claim_inbound_delivery,
    settle_inbound_delivery,
)
from tai42_kit.conversations.pending_reply import RedisCorrelationStore
from tai42_kit.net.request_body import RequestBodyTooLargeError, read_bounded_body
from tai42_kit.settings import settings_env

from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.probe_record import open_probe_store, push_probe_record, read_probe_records

#: The header every post to a door carries, and the value the fake services send in it.
DOOR_SECRET_HEADER: Final[str] = "X-E2E-Channel-Secret"
DOOR_SECRET: Final[str] = "e2e-channel-door"

#: The longest body a door reads, in bytes.
DOOR_BODY_BYTES_MAX: Final[int] = 64 * 1024

#: A recipient named so has its address read slowly: the answer comes once the harness records its release.
HELD_RECIPIENT_PREFIX: Final[str] = "held-recipient-"

_HELD_SECONDS_MAX: Final = 30
_SEEN_SECONDS: Final = 3600

_pending: Final = RedisCorrelationStore("e2e:account_channel:pending:", open_probe_store)


def sends_key(connector_id: str, address: str) -> str:
    """The probe key each send to the participant ``address`` is recorded under."""
    return f"account_send:{connector_id}:{address}"


def reads_key(connector_id: str, account: str) -> str:
    """The probe key each read of a connection by its ``account``, or its id for the default one, is recorded under."""
    return f"account_read:{connector_id}:{account}"


def address_release_key(connector_id: str, address: str) -> str:
    """The probe key whose first record lets the reads of the held recipient ``address`` answer."""
    return f"account_address_release:{connector_id}:{address}"


def _pending_key(connector_id: str, account: str, address: str) -> str:
    return f"{connector_id}:{account}:{address}"


async def _record_read(connector_id: str, named: str, by: Literal["address", "send", "door"]) -> None:
    await push_probe_record(reads_key(connector_id, named), {"by": by, "pid": os.getpid()})


class AccountChannel:
    """A channel whose accounts are the connections of its connector; it reaches no medium and delivers no form.

    A question answered on the medium is held for the asked participant on the account, one at a time; one answered
    by its link is not. A send with no sender goes out from the connection :attr:`default_connection_setting` names.
    """

    max_message_chars: ClassVar[int] = 8000
    supports_media_notifications: ClassVar[bool] = True
    connector_id: ClassVar[str]
    default_connection_setting: ClassVar[str]

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        _, target = await self._target(recipient, sender_identity, by="address")
        if target.address.startswith(HELD_RECIPIENT_PREFIX):
            await self._released(target.address)
        return target

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        connection, target = await self._target(notification.recipient, notification.sender_identity, by="send")
        media = [item.url for item in notification.media or []]
        return await self._send(connection, target, {"act": "notify", "text": notification.message, "media": media})

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        connection, target = await self._target(delivery.recipient, delivery.sender_identity, by="send")
        record = {
            "act": "deliver",
            "text": delivery.question,
            "interaction_id": delivery.interaction_id,
            "answer_format": delivery.answer_format,
            "callback_url": delivery.callback_url,
        }
        if delivery.answer_format in CALLBACK_LINK_FORMATS:
            return await self._send(connection, target, record)
        key = _pending_key(self.connector_id, target.our_identity, target.address)
        await _pending.reserve(
            key,
            Correlation(
                callback_url=delivery.callback_url,
                interaction_id=delivery.interaction_id,
                ttl_deadline=delivery.timeout_at,
                on_mismatch=delivery.on_mismatch,
                wording=delivery.wording,
            ),
        )
        try:
            return await self._send(connection, target, record)
        except Exception:
            await _pending.release_for(key, delivery.interaction_id)
            raise

    async def settle(self, settlement: ChannelSettlement) -> None:
        if settlement.recipient is None:
            return  # no question is delivered without a recipient
        account = settlement.sender_identity or await self._default_account()
        key = _pending_key(self.connector_id, account, settlement.recipient)
        await _pending.release_for(key, settlement.interaction_id)

    async def _released(self, address: str) -> None:
        from tai42_e2e.waiting import wait_for_async

        key = address_release_key(self.connector_id, address)
        await wait_for_async(
            lambda: read_probe_records(key),
            deadline=_HELD_SECONDS_MAX,
            message=f"the address read of {address} was never released",
        )

    async def _send(
        self, connection: ResolvedConnection, target: ChannelAddress, record: dict[str, Any]
    ) -> SendOutcome:
        """Hand one message to the medium, which takes it: ``record`` and what the call carried are recorded."""
        message_id = uuid4().hex
        await push_probe_record(
            sends_key(self.connector_id, target.address),
            {
                **record,
                "our_identity": target.our_identity,
                "connection_id": connection.id,
                "credential": {
                    key: fingerprint(value.get_secret_value()) for key, value in connection.credential.fields.items()
                },
                "message_id": message_id,
                "pid": os.getpid(),
            },
        )
        return SendOutcome(our_identity=target.our_identity, address=target.address, message_ids=[message_id])

    async def _target(
        self, recipient: str | None, sender_identity: str | None, *, by: Literal["address", "send"]
    ) -> tuple[ResolvedConnection, ChannelAddress]:
        """The connection a send goes out from, read once, and its two addresses."""
        if recipient is None:
            raise ChannelAddressError(f"a send on {self.connector_id} names its recipient")
        named = sender_identity or self._default_connection_id()
        await _record_read(self.connector_id, named, by)
        if sender_identity is None:
            connection = await tai42_app.connectors.resolve_by_id(named)
        else:
            connection = await tai42_app.connectors.resolve_by_account(self.connector_id, named)
        if isinstance(connection, ConnectionRefusal):
            raise ChannelAddressError(connection.text)
        if connection is None or connection.account_identity is None:
            raise ChannelAddressError(f"no connection of {self.connector_id} stands for {named}")
        return connection, ChannelAddress(our_identity=connection.account_identity, address=recipient)

    def _default_connection_id(self) -> str:
        connection_id = settings_env().get(self.default_connection_setting)
        if not connection_id:
            raise ChannelDeliveryError(f"a send with no sender needs {self.default_connection_setting}")
        return connection_id

    async def _default_account(self) -> str:
        """The default connection's account, whether or not the connection is served."""
        connection_id = self._default_connection_id()
        for facts in await tai42_app.connectors.list_connections(self.connector_id):
            if facts.connection_id == connection_id and facts.account_identity is not None:
                return facts.account_identity
        raise ChannelAddressError(f"no connection of {self.connector_id} stands for {connection_id}")


class AccountPost(BaseModel):
    """One post to a door: the ``account`` it is for, and a participant's message or, with ``event``, the account's."""

    model_config = ConfigDict(extra="forbid")

    account: str
    message_id: str
    client_address: str = ""
    text: str = ""
    event: str | None = None


#: Where a post ended: no served connection of the account; its event; a repeat of a handled message; a question's
#: answer, taken or kept open; no route of the account; a route's turn.
type DoorEnd = Literal["no_connection", "event", "repeated", "answered", "answer_refused", "no_route", "accepted"]


class DoorAnswer(BaseModel):
    """What a door answers a post it authenticated: where the post ``ended``, and the worker that took it."""

    ended: DoorEnd
    pid: int


async def receive_post(
    request: Request, *, channel: str, connector_id: str, out_of_use: tuple[str, str] | None = None
) -> Response:
    """Take one post in at ``channel``'s door: ``413`` past the bound, ``401`` without the secret, else its end.

    ``out_of_use`` is the event that takes its account out of use, with the text written on the account's connection;
    any other event changes nothing. A message whose first post is still handled is answered ``503``.
    """
    try:
        body = await read_bounded_body(request, DOOR_BODY_BYTES_MAX)
    except RequestBodyTooLargeError:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    if not hmac.compare_digest(request.headers.get(DOOR_SECRET_HEADER, "").encode(), DOOR_SECRET.encode()):
        return JSONResponse({"error": "verification failed"}, status_code=401)
    post = AccountPost.model_validate_json(body)
    await _record_read(connector_id, post.account, "door")
    connection = await tai42_app.connectors.resolve_by_account(connector_id, post.account)
    if connection is None or isinstance(connection, ConnectionRefusal):
        return _ended("no_connection")
    if post.event is not None:
        if out_of_use is not None and post.event == out_of_use[0]:
            await tai42_app.connectors.write_error(connection.id, out_of_use[1])
        return _ended("event")
    try:
        async with open_probe_store() as store:
            claim = await claim_inbound_delivery(store, f"e2e:account_channel:seen:{connector_id}:{post.message_id}")
    except DeliveryInFlightError:
        return JSONResponse({"error": "delivery in flight"}, status_code=503)
    if claim is None:
        return _ended("repeated")
    async with settle_inbound_delivery(open_probe_store, claim, window_seconds=_SEEN_SECONDS):
        return _ended(await _take_message(post, channel=channel, connector_id=connector_id))


async def _take_message(post: AccountPost, *, channel: str, connector_id: str) -> DoorEnd:
    """The message as the pending question's answer, else as a turn of the account's route."""
    result = await tai42_app.channels.handle_inbound_answer(
        channel_id=channel,
        correlation_key=_pending_key(connector_id, post.account, post.client_address),
        answer=post.text,
        store=_pending,
        bridge=InboundBridge(
            channel_id=channel,
            our_identity=post.account,
            client_address=post.client_address,
            cap_key=post.client_address,
            provider_message_id=post.message_id,
            medium_message_id=post.message_id,
            reply_to_medium_message_id=None,
            bridge_text=post.text,
        ),
    )
    if result.outcome is InboundAnswerOutcome.FORWARDED:
        return "answered"
    if result.outcome is InboundAnswerOutcome.RETRY_KEPT:
        return "answer_refused"
    if result.outcome is not InboundAnswerOutcome.NO_CORRELATION:
        return "accepted"
    try:
        await tai42_app.conversations.accept(
            channel=channel,
            our_identity=post.account,
            client_address=post.client_address,
            cap_key=post.client_address,
            text=post.text,
            provider_message_id=post.message_id,
            medium_message_id=post.message_id,
            reply_to_medium_message_id=None,
        )
    except LookupError:
        return "no_route"
    return "accepted"


def _ended(end: DoorEnd) -> JSONResponse:
    return JSONResponse(DoorAnswer(ended=end, pid=os.getpid()).model_dump())


__all__ = [
    "DOOR_BODY_BYTES_MAX",
    "DOOR_SECRET",
    "DOOR_SECRET_HEADER",
    "HELD_RECIPIENT_PREFIX",
    "AccountChannel",
    "AccountPost",
    "DoorAnswer",
    "DoorEnd",
    "address_release_key",
    "reads_key",
    "receive_post",
    "sends_key",
]
