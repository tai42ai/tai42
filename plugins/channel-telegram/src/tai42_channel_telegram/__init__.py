"""Telegram channel plugin.

A :class:`~tai42_contract.channels.Channel` whose accounts are Telegram bots, each a
connection of the plugin's connector: it delivers questions and notifications to a chat
and hands what a person sends the bot to the platform. Importing this package does NOT
register anything (library use); the runtime imports
:mod:`tai42_channel_telegram.register`.
"""

from tai42_channel_telegram.channel import TelegramChannel
from tai42_channel_telegram.settings import TelegramSettings, telegram_settings

__all__ = ["TelegramChannel", "TelegramSettings", "telegram_settings"]
