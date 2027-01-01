"""Tests for the ``Channel`` Protocol shape and its optional-member conventions."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

import pytest


def _address() -> Any:
    from tai42_contract.channels import ChannelAddress

    return ChannelAddress(our_identity="bot-1", address="alice")


def _outcome() -> Any:
    from tai42_contract.channels import SendOutcome

    return SendOutcome(our_identity="bot-1", address="alice", message_ids=["m-1"])


def test_channel_protocol_is_runtime_checkable_and_shaped():
    from tai42_contract.channels import Channel, ChannelDelivery, ChannelNotification

    class _Ok:
        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

        async def notify(self, notification: ChannelNotification) -> Any:
            return _outcome()

    class _DeliverOnly:
        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

    class _Missing:
        pass

    assert isinstance(_Ok(), Channel)
    # ``notify`` is a required protocol member, not an optional extra.
    assert not isinstance(_DeliverOnly(), Channel)
    assert not isinstance(_Missing(), Channel)


def test_deliver_is_a_coroutine_signature():
    from tai42_contract.channels import Channel

    assert inspect.iscoroutinefunction(Channel.deliver)
    sig = inspect.signature(Channel.deliver)
    assert list(sig.parameters) == ["self", "delivery"]


def test_notify_is_a_coroutine_signature():
    from tai42_contract.channels import Channel

    assert inspect.iscoroutinefunction(Channel.notify)
    sig = inspect.signature(Channel.notify)
    assert list(sig.parameters) == ["self", "notification"]


def test_sends_return_a_send_outcome():
    from tai42_contract.channels import Channel

    # ``notify`` and ``deliver`` both report the identity and address the send went
    # from and to and the per-message ids the medium assigned it.
    assert inspect.signature(Channel.notify).return_annotation == "SendOutcome"
    assert inspect.signature(Channel.deliver).return_annotation == "SendOutcome"


def test_resolve_address_is_an_async_protocol_member():
    from tai42_contract.channels import Channel

    assert inspect.iscoroutinefunction(Channel.resolve_address)
    sig = inspect.signature(Channel.resolve_address)
    assert list(sig.parameters) == ["self", "recipient", "sender_identity"]
    assert sig.return_annotation == "ChannelAddress"

    class _NoResolve:
        async def deliver(self, delivery: Any) -> Any:
            return _outcome()

        async def notify(self, notification: Any) -> Any:
            return _outcome()

    assert not isinstance(_NoResolve(), Channel)


def test_notify_protocol_default_raises_not_implemented():
    from tai42_contract.channels import Channel, ChannelDelivery, ChannelNotification

    class _DeliverCapableOnly(Channel):
        """Explicit subclass keeping the inherited ``notify`` default body."""

        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

    # Pyright treats the ``raise NotImplementedError`` protocol body as abstract;
    # the contract supplies it as a real, loud default, so instantiating is intended.
    channel = _DeliverCapableOnly()  # pyright: ignore[reportAbstractUsage]
    with pytest.raises(NotImplementedError):
        asyncio.run(channel.notify(ChannelNotification(message="ping")))


def test_channel_capability_flags_are_an_optional_getattr_convention():
    from tai42_contract.channels import Channel

    # The flags are NOT Protocol members — the Channel Protocol carries no
    # class-level default, so a channel that sets them opts in explicitly.
    assert not hasattr(Channel, "supports_media_notifications")
    assert not hasattr(Channel, "supports_template_notifications")
    assert not hasattr(Channel, "supports_interactive_notifications")

    class _Rich(Channel):
        supports_media_notifications = True
        supports_template_notifications = True

        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: Any) -> Any:
            return _outcome()

        async def notify(self, notification: Any) -> Any:
            return _outcome()

    rich = _Rich()
    # A channel that sets the flags = True advertises support.
    assert getattr(rich, "supports_media_notifications", False) is True
    assert getattr(rich, "supports_template_notifications", False) is True


def test_capability_flags_do_not_tighten_structural_channel_check():
    from tai42_contract.channels import Channel, ChannelDelivery, ChannelNotification

    # A text-only channel that never declares the optional capability flags is
    # still a Channel — the flags are not Protocol members, so they play no part
    # in the runtime structural check, and getattr yields the False default.
    class _TextOnly:
        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

        async def notify(self, notification: ChannelNotification) -> Any:
            return _outcome()

    text_only = _TextOnly()
    assert isinstance(text_only, Channel)
    assert not hasattr(text_only, "supports_media_notifications")
    assert getattr(text_only, "supports_media_notifications", False) is False
    assert getattr(text_only, "supports_template_notifications", False) is False


def test_validate_form_schema_hook_is_optional_and_does_not_tighten_the_check():
    from tai42_contract.channels import Channel, ChannelDelivery, ChannelNotification

    # ``validate_form_schema`` follows the capability-flag convention: an optional
    # member, NOT a Protocol method, so a channel that omits it is still a Channel
    # and getattr yields None; a channel that declares it is read the same way.
    class _NoHook:
        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

        async def notify(self, notification: ChannelNotification) -> Any:
            return _outcome()

    class _WithHook(_NoHook):
        def validate_form_schema(self, schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
            raise ValueError(f"nope: {sorted(option_fields)}")

    no_hook = _NoHook()
    with_hook = _WithHook()
    assert isinstance(no_hook, Channel)
    assert isinstance(with_hook, Channel)
    assert getattr(no_hook, "validate_form_schema", None) is None
    assert getattr(with_hook, "validate_form_schema", None) is not None
    with pytest.raises(ValueError, match="nope: \\['size'\\]"):
        with_hook.validate_form_schema({"type": "object"}, "q", {"size"})


@pytest.mark.parametrize(
    ("member", "declared"),
    [
        ("connector_id", "acme"),
        ("fetches_media_from_this_deployment", True),
        ("confirms_delivery_by_receipt", True),
    ],
)
def test_a_class_attribute_declaration_is_optional_and_does_not_tighten_the_check(member: str, declared: Any):
    from tai42_contract.channels import Channel, ChannelDelivery, ChannelNotification

    class _Plain:
        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

        async def notify(self, notification: ChannelNotification) -> Any:
            return _outcome()

    declaring = type("_Declaring", (_Plain,), {member: declared})
    assert isinstance(_Plain(), Channel)
    assert isinstance(declaring(), Channel)
    assert not hasattr(Channel, member)


def test_signal_working_is_optional_and_does_not_tighten_the_check():
    from tai42_contract.channels import Channel, ChannelDelivery, ChannelNotification

    # ``signal_working`` / ``working_signal_expiry_seconds`` follow the optional-member
    # convention: not Protocol members, so a channel that omits both is still a Channel
    # and getattr yields None; a channel that declares them is read the same way.
    class _NoHook:
        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

        async def notify(self, notification: ChannelNotification) -> Any:
            return _outcome()

    class _WithSignal(_NoHook):
        working_signal_expiry_seconds: float | None = 25.0

        async def signal_working(
            self,
            *,
            recipient: str,
            sender_identity: str | None = None,
            medium_message_id: str | None = None,
            active: bool = True,
        ) -> None:
            return None

    no_hook = _NoHook()
    with_signal = _WithSignal()
    assert isinstance(no_hook, Channel)
    assert isinstance(with_signal, Channel)
    assert getattr(no_hook, "working_signal_expiry_seconds", None) is None
    assert getattr(with_signal, "working_signal_expiry_seconds", None) == 25.0
    assert getattr(no_hook, "signal_working", None) is None
    assert getattr(with_signal, "signal_working", None) is not None
    # Neither is a Protocol member.
    assert not hasattr(Channel, "working_signal_expiry_seconds")
    assert not hasattr(Channel, "signal_working")


def test_settle_is_optional_and_does_not_tighten_the_check():
    from tai42_contract.channels import Channel, ChannelDelivery, ChannelNotification, ChannelSettlement

    # ``settle`` follows the optional-member convention: not a Protocol member, so a
    # channel that keeps and shows nothing of a question omits it and is still a Channel; a
    # channel that declares it is read the same way, with ``getattr(channel, "settle", None)``.
    class _NoSettle:
        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

        async def notify(self, notification: ChannelNotification) -> Any:
            return _outcome()

    class _WithSettle(_NoSettle):
        def __init__(self) -> None:
            self.settled: list[ChannelSettlement] = []

        async def settle(self, settlement: ChannelSettlement) -> None:
            self.settled.append(settlement)

    no_settle = _NoSettle()
    with_settle = _WithSettle()
    assert isinstance(no_settle, Channel)
    assert isinstance(with_settle, Channel)
    assert getattr(no_settle, "settle", None) is None
    member = getattr(with_settle, "settle", None)
    assert member is not None
    settlement = ChannelSettlement(
        interaction_id="int-1", recipient="alice", timeout_at=datetime(2030, 1, 1, tzinfo=UTC), end="answered"
    )
    asyncio.run(member(settlement))
    assert with_settle.settled == [settlement]
    assert not hasattr(Channel, "settle")


def test_react_to_message_is_optional_and_does_not_tighten_the_check():
    from tai42_contract.channels import Channel, ChannelDelivery, ChannelNotification, MessageReaction

    class _NoReactions:
        async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> Any:
            return _address()

        async def deliver(self, delivery: ChannelDelivery) -> Any:
            return _outcome()

        async def notify(self, notification: ChannelNotification) -> Any:
            return _outcome()

    class _WithReactions(_NoReactions):
        supports_message_reactions = True

        async def react_to_message(self, reaction: MessageReaction) -> None:
            return None

    assert isinstance(_NoReactions(), Channel)
    assert isinstance(_WithReactions(), Channel)
    assert not hasattr(Channel, "supports_message_reactions")
    assert not hasattr(Channel, "react_to_message")
