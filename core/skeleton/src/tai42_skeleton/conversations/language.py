"""The languages of a conversation: the one place that decides them.

Every reader of a conversation's language — the platform's fixed replies, a turn's payload and its
ambient state context — takes the list :func:`conversation_locales` answers and orders nothing of its own.
"""

from __future__ import annotations

from typing import Final

from tai42_contract.conversations import ConversationRoute, Person
from tai42_contract.locale import locale_fallback_chain

from tai42_skeleton.channels.registry import resolve_channel
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.run_identity import answered_conversation, conversation_sender_identity

_NO_CONVERSATION: Final = "this act is in no conversation, so there is none to state a language for"


def known_locales(*known: str | None) -> tuple[str, ...]:
    """The languages of ``known``, most specific first, each followed by its shorter forms; ``None`` names none."""
    return tuple(dict.fromkeys(tag for locale in known if locale is not None for tag in locale_fallback_chain(locale)))


async def conversation_locales(
    route: ConversationRoute | None, *, thread_id: str, person: Person | None, inbound_locale: str | None
) -> tuple[str, ...]:
    """The languages to try for the conversation on ``thread_id``, most specific first; ``()`` when none is known.

    The language its run last stated, then the stored locale of ``person``, then ``inbound_locale``
    (the message's own hint), then ``route``'s, each followed by its shorter forms. The first is the
    conversation's language.
    """
    return known_locales(
        await cache.get_conversations_manager().records.get_thread_locale(thread_id),
        person.locale if person is not None else None,
        inbound_locale,
        route.locale if route is not None else None,
    )


async def acting_thread() -> str:
    """The thread, as it stands now, of the conversation the running act answers; :class:`ValueError` where none.

    The conversation is :func:`answered_conversation`'s; its thread is the one a message from its participant keys
    to now, so a link or an unlink that lands while the run is under way is followed.
    """
    # Deferred: the turn package reads this module.
    from tai42_skeleton.conversations.turn.routing import resolve_thread_id

    answered = await answered_conversation()
    if answered is None:
        raise ValueError(_NO_CONVERSATION)
    route, address = answered
    return await resolve_thread_id(route, address)


async def conversation_thread(channel: str, recipient: str) -> str:
    """The thread, as it stands now, of the conversation ``recipient`` on ``channel`` is in.

    It is the one a message from them keys to. The channel refuses a recipient it would not send to; an
    identity no route serves raises :class:`LookupError`.
    """
    # Deferred: the turn package reads this module.
    from tai42_skeleton.conversations.send_media import send_route
    from tai42_skeleton.conversations.turn.routing import resolve_thread_id

    sender = await conversation_sender_identity(channel, recipient)
    address = await resolve_channel(channel).resolve_address(
        recipient, None if sender is None else sender.sender_identity
    )
    route = await send_route(channel, address.our_identity)
    if route is None:
        raise LookupError(
            f"conversations: no route of channel {channel!r} serves the identity {address.our_identity!r}"
        )
    return await resolve_thread_id(route, canonical_address(address.address))


__all__ = ["acting_thread", "conversation_locales", "conversation_thread", "known_locales"]
