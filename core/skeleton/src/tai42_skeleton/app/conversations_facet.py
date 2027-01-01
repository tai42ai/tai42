"""The ``app.conversations`` namespace, forwarding to the conversation bridge.

Forwards to the bridge in :mod:`tai42_skeleton.conversations`. ``accept`` turns a received
message into its route's turn and returns the new message's id; ``accept_reaction`` turns a
participant's emoji on a message into an event turn on their thread; ``record_delivery_status`` is the
out-of-band sink an adapter calls when a provider later reports an outbound message's terminal
fate; ``await_delivery`` holds an adapter's next send until its previous message is reported
delivered; ``send_recorded`` records a send the adapter makes itself; ``reply_texts`` gives an
adapter the texts of a conversation's replies; ``reads_route`` answers whether a principal reads
the route bound to an identity.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.conversations import ConversationTargetKind, DeliveryReceipt, TargetBindValidator

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tai42_contract.app import PendingMessage
    from tai42_contract.channels import MessageReactionIn, SendOutcome
    from tai42_contract.conversations import AnswerPart, InboundRejectionReason, ResolvedReplyTexts
    from tai42_contract.interactions.models import LocationElement, MediaItem

    from tai42_skeleton.app.server import TaiMCP


class ConversationsFacet:
    """``app.conversations`` — the bridge's inbound + delivery-receipt entry surface (``AppConversations``)."""

    __slots__ = ("_app",)

    def __init__(self, app: TaiMCP) -> None:
        """Bind the owning ``app``."""
        self._app = app

    async def accept(
        self,
        channel: str,
        our_identity: str,
        client_address: str,
        cap_key: str,
        text: str,
        provider_message_id: str,
        medium_message_id: str | None,
        reply_to_medium_message_id: str | None,
        params: dict[str, str] | None = None,
        form: dict[str, Any] | None = None,
        attachments: list[MediaItem] | None = None,
        location: LocationElement | None = None,
        locale: str | None = None,
        form_tag: str | None = None,
    ) -> str:
        """Turn a received message into its route's turn and return the new message's id."""
        return await self._app._conversation_accept(
            channel,
            our_identity,
            client_address,
            cap_key,
            text,
            provider_message_id,
            medium_message_id,
            reply_to_medium_message_id,
            params=params,
            form=form,
            attachments=attachments,
            location=location,
            locale=locale,
            form_tag=form_tag,
        )

    async def accept_reaction(
        self, channel: str, our_identity: str, client_address: str, cap_key: str, reaction: MessageReactionIn
    ) -> None:
        """Turn a participant's emoji on a message, or its removal, into an event turn on their thread."""
        await self._app._conversation_accept_reaction(channel, our_identity, client_address, cap_key, reaction)

    async def record_delivery_status(
        self, channel: str, provider_message_id: str, status: DeliveryReceipt, *, errors: Any = None
    ) -> None:
        """Record a provider's terminal delivery status for an outbound message."""
        await self._app._conversation_record_delivery_status(channel, provider_message_id, status, errors=errors)

    async def await_delivery(self, channel: str, provider_message_id: str) -> None:
        """Hold until ``provider_message_id`` on ``channel`` is reported delivered, or the receipt wait elapses."""
        from tai42_skeleton.conversations.outbound_order import await_delivery

        await await_delivery(channel, provider_message_id)

    async def send_recorded(
        self,
        *,
        channel: str,
        our_identity: str,
        client_address: str,
        content: AnswerPart,
        send: Callable[[], Awaitable[SendOutcome]],
    ) -> SendOutcome:
        """Record a send a channel plugin makes itself, record first, and return its outcome."""
        return await self._app._conversation_send_recorded(
            channel=channel,
            our_identity=our_identity,
            client_address=client_address,
            content=content,
            send=send,
        )

    async def notify_inbound_rejected(
        self,
        *,
        channel_id: str,
        recipient: str,
        sender_identity: str,
        kind: str,
        reason: InboundRejectionReason,
        locale: str | None = None,
    ) -> None:
        """Reply once and record a platform event when a recognised inbound content cannot become a turn."""
        await self._app._conversation_notify_inbound_rejected(
            channel_id=channel_id,
            recipient=recipient,
            sender_identity=sender_identity,
            kind=kind,
            reason=reason,
            locale=locale,
        )

    async def reply_texts(
        self,
        *,
        channel: str,
        our_identity: str | None,
        client_address: str | None,
        inbound_locale: str | None,
    ) -> ResolvedReplyTexts:
        """The replies of one conversation of ``channel``, in the route's texts for its language."""
        from tai42_skeleton.conversations.reply_texts import conversation_reply_texts

        return await conversation_reply_texts(
            channel=channel,
            our_identity=our_identity,
            client_address=client_address,
            inbound_locale=inbound_locale,
        )

    async def pending_messages(self, *, after: str) -> list[PendingMessage]:
        """The participant messages accepted after ``after`` on its own thread and not yet carried into a turn."""
        return await self._app._conversation_pending_messages(after=after)

    async def reads_route(self, channel: str, our_identity: str, *, principal: str) -> bool:
        """Whether ``principal`` reads the conversation route bound to ``our_identity`` on ``channel``."""
        return await self._app._conversation_reads_route(channel, our_identity, principal=principal)

    def register_target_validator(
        self, target_kind: ConversationTargetKind, target_name: str, validator: TargetBindValidator
    ) -> None:
        """Register a bind ``validator`` for the ``(target_kind, target_name)`` the plugin owns."""
        self._app._target_validator_registry.register(target_kind, target_name, validator)
