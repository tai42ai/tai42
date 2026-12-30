"""Channel fakes that answer the ``Channel`` protocol's address side."""

from __future__ import annotations

from tai42_contract.channels import ChannelAddress, ChannelDelivery, ChannelNotification, SendOutcome


class AddressingChannel:
    """Base for channel fakes: the ``Channel`` protocol's address side.

    ``resolve_address`` answers the send's own recipient and identity, or the fake's defaults
    when the send names none, and :meth:`outcome` reports a completed send from the same
    address with the provider ids the fake assigned it.
    """

    default_identity = "+15550001111"
    default_recipient = "+15550002222"

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        return self._address(recipient, sender_identity)

    def _address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        return ChannelAddress(
            our_identity=sender_identity or self.default_identity, address=recipient or self.default_recipient
        )

    def outcome(self, send: ChannelNotification | ChannelDelivery, message_ids: list[str]) -> SendOutcome:
        address = self._address(send.recipient, send.sender_identity)
        return SendOutcome(our_identity=address.our_identity, address=address.address, message_ids=message_ids)


class NotifyRecordingChannel(AddressingChannel):
    """Records every notification handed to ``notify``; each outcome carries ``ids`` as its outbound ids."""

    def __init__(self, ids: list[str] | None = None) -> None:
        self.notifications: list[ChannelNotification] = []
        self._ids = list(ids or [])

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:  # pragma: no cover - unused
        return self.outcome(delivery, [])

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        self.notifications.append(notification)
        return self.outcome(notification, self._ids)


class FailingNotifyChannel(AddressingChannel):
    """A channel whose ``notify`` raises, counting each attempt in ``calls``."""

    def __init__(self) -> None:
        self.calls = 0

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:  # pragma: no cover - unused
        return self.outcome(delivery, [])

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        self.calls += 1
        raise RuntimeError("provider unreachable")


class DeliverOnlyChannel(AddressingChannel):
    """Base for delivery-focused channel fakes: satisfies the full ``Channel``
    protocol by declaring it cannot notify — ``notify`` raises
    ``NotImplementedError``, exactly as the contract prescribes for a channel
    without a notify capability. Subclasses implement ``deliver``."""

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        raise NotImplementedError
