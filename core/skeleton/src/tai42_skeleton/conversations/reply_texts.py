"""The text of each reply in one conversation: the route's own for its language, else the declared built-in one.

The one place a reply's code becomes a sentence, for the platform's own lines and, through
``tai42_app.conversations.reply_texts``, for every channel's.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, cast

from babel.core import Locale, UnknownLocaleError
from tai42_contract.conversations import (
    ConversationRoute,
    PluralCategory,
    PluralForms,
    ReplyTemplate,
    ReplyTextDeclaration,
    ReplyTexts,
    ResolvedReplyTexts,
)
from tai42_contract.locale import locale_fallback_chain, normalize_optional_locale
from tai42_kit.utils.data.number_text import number_text

from tai42_skeleton.channels.registry import declared_reply_texts, resolve_channel
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.reply_codes import PLATFORM_REPLY_TEXTS

# The language every declared text is written in.
_BUILT_IN_LOCALE: Final = "en"


def admitted_reply_texts(channel: str | None) -> Mapping[str, ReplyTextDeclaration]:
    """The replies a route may word, by code: the platform's, and those the channel of its door declares.

    ``channel`` is ``None`` for a door that is no channel's; an unknown one raises ``ValueError``.
    """
    if channel is None:
        return PLATFORM_REPLY_TEXTS
    own = declared_reply_texts(resolve_channel(channel))
    return {**PLATFORM_REPLY_TEXTS, **{declaration.code: declaration for declaration in own}}


def _plural_category(locale: str, number: float) -> PluralCategory:
    # The CLDR category of ``number`` in ``locale``, by the nearest of its shorter forms CLDR has rules for; a
    # language it has none for counts by CLDR's root rule, which knows ``other`` alone.
    for tag in locale_fallback_chain(locale):
        try:
            return cast("PluralCategory", Locale.parse(tag, sep="-").plural_form(number))
        except (UnknownLocaleError, ValueError):
            continue
    return "other"


def _filling(value: str | float) -> str:
    return number_text(value) if isinstance(value, float) else str(value)


@dataclass(frozen=True, slots=True)
class ConversationReplyTexts:
    """The replies of one conversation: those ``declared``, the route's ``texts`` and the languages to try, in order."""

    declared: Mapping[str, ReplyTextDeclaration]
    texts: ReplyTexts | None
    locales: tuple[str, ...]

    def text(self, code: str, **tokens: str | float) -> str:
        """The text of ``code`` as a person reads it, its marks filled from ``tokens``."""
        declaration, template = self.declared[code], self.template(code)
        if tokens.keys() != set(declaration.tokens):
            raise ValueError(f"the reply {code!r} is drawn with {sorted(declaration.tokens)}, got {sorted(tokens)}")
        text = template.text
        if isinstance(text, PluralForms):
            count = tokens[cast("str", declaration.plural_token)]
            if isinstance(count, str):
                raise TypeError(f"the reply {code!r} counts {declaration.plural_token!r}: it takes a number")
            text = text.form(_plural_category(template.locale, count))
        return declaration.fill(text, {token: _filling(value) for token, value in tokens.items()})

    def template(self, code: str) -> ReplyTemplate:
        """What :meth:`text` draws ``code`` from."""
        declaration = self.declared[code]
        held = None if self.texts is None else self.texts.held(code, self.locales)
        locale, text = held if held is not None else (_BUILT_IN_LOCALE, declaration.default)
        return ReplyTemplate(text=text, locale=locale, plural_token=declaration.plural_token)


def resolved_reply_texts(
    route: ConversationRoute | None, locales: tuple[str, ...], *, channel: str | None = None
) -> ResolvedReplyTexts:
    """The replies of a conversation on ``route`` whose languages are ``locales``, most specific first.

    They are the platform's, and with ``channel`` that channel's own too. A ``None`` route gives the built-in texts.
    """
    return ConversationReplyTexts(
        declared=admitted_reply_texts(channel), texts=None if route is None else route.reply_texts, locales=locales
    )


async def conversation_reply_texts(
    *, channel: str, our_identity: str | None, client_address: str | None, inbound_locale: str | None
) -> ResolvedReplyTexts:
    """The replies of the conversation ``client_address`` has with ``our_identity`` on ``channel``.

    See :meth:`~tai42_contract.app.facets.AppConversations.reply_texts`.
    """
    # Deferred: the turn package reads this module.
    from tai42_skeleton.conversations.language import known_locales
    from tai42_skeleton.conversations.send_media import send_route
    from tai42_skeleton.conversations.turn.standing_locales import address_locales

    hint = normalize_optional_locale(inbound_locale)
    route = None
    if our_identity is not None and cache.get_conversations_manager().durable:
        route = await send_route(channel, our_identity)
    if route is None:
        # The built-in texts have one language.
        return resolved_reply_texts(None, (), channel=channel)
    if client_address is None:
        locales = known_locales(hint, route.locale)
    else:
        locales = await address_locales(route, canonical_address(client_address), inbound_locale=hint)
    return resolved_reply_texts(route, locales, channel=channel)


__all__ = ["ConversationReplyTexts", "admitted_reply_texts", "conversation_reply_texts", "resolved_reply_texts"]
