"""A web chat's settings: its own values over the installation's."""

from __future__ import annotations

from tai42_kit.settings import own_over

from tai42_channel_web.settings import WebSettings, web_settings
from tai42_channel_web.store.chat_settings import WebChatSettings, get_chat_settings


def settings_over(own: WebChatSettings | None) -> WebSettings:
    """The installation's settings with the values ``own`` sets laid over them.

    ``own.media`` is no part of them: it is laid over the media settings, a group of their own.
    """
    return own_over(web_settings(), None if own is None else own.model_copy(update={"media": None}))


async def chat_settings(identity: str) -> WebSettings:
    """The settings of the chat ``identity``: the values its record sets, the installation's for the rest."""
    return settings_over(await get_chat_settings(identity))
