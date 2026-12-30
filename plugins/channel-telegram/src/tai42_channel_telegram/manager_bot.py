"""What the deployment's manager bot does at Telegram: made ready, it writes in a chat and hands a bot's token over."""

from __future__ import annotations

from typing import Any

from pydantic import SecretStr
from tai42_kit.settings import require_secret

from tai42_channel_telegram.client import call_method
from tai42_channel_telegram.settings import telegram_settings
from tai42_channel_telegram.webhook_setup import set_webhook

_CONTEXT = "the manager bot"


def _manager_token() -> str:
    return require_secret(telegram_settings().manager_bot_token, _CONTEXT, "CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN")


async def ready_manager_bot() -> str:
    """Let the manager bot create bots and point its webhook at its door; its username."""
    token = _manager_token()
    bot = (await call_method(token, "getMe", {}, context=_CONTEXT))["result"]
    if not bot.get("can_manage_bots"):
        await call_method(token, "setMySettings", {"can_manage_bots": True}, context=_CONTEXT)
    await set_webhook(token, "/manager", ["message"], context=_CONTEXT)
    return bot["username"]


async def write_in_chat(chat_id: int, text: str, reply_markup: dict[str, Any]) -> None:
    """Send ``text`` to the chat ``chat_id`` as the manager bot, with the keyboard ``reply_markup``."""
    payload = {"chat_id": chat_id, "text": text, "reply_markup": reply_markup}
    await call_method(_manager_token(), "sendMessage", payload, context=f"chat {chat_id}")


async def managed_bot_token(bot_id: str) -> SecretStr:
    """The current token of the bot ``bot_id``, which the manager bot manages."""
    answer = await call_method(
        _manager_token(), "getManagedBotToken", {"user_id": int(bot_id)}, context=f"bot {bot_id}"
    )
    return SecretStr(answer["result"])
