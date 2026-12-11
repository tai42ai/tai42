"""Telegram channel settings.

Two groups read the ``CHANNEL_TELEGRAM_`` prefix: :class:`TelegramSettings` (bot
credential, recipient allowlist + default, webhook secret, HTTP budget, option-tap and
dedupe windows) and :class:`TelegramCorrelationSettings` (the correlation store's Redis
connection). Both are exposed through ``@settings_cache`` accessors (dropped on a
soft restart). Credentials are ``SecretStr`` (masked in repr/logs/model_dump);
fields default ``None`` so importing never demands config, and the kit's
``require``/``require_secret`` raise loudly at use, naming the missing env var.
"""

from __future__ import annotations

import json
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import NoDecode, SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class TelegramSettings(TaiBaseSettings):
    """``CHANNEL_TELEGRAM_*`` settings: bot credential, recipient allowlist, webhook secret, and HTTP budget."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_TELEGRAM_")

    bot_token: SecretStr | None = Field(
        default=None, description="Telegram bot token from BotFather, used to call the Bot API."
    )
    allowed_recipients: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Chats a caller may ask to send to, as numeric chat ids or @usernames; any other is refused. "
            "Comma-separated or a JSON list."
        ),
    )
    default_recipient: str | None = Field(
        default=None,
        description="Chat a message goes to when the caller names none; not checked against the allowed list.",
    )
    webhook_secret: SecretStr | None = Field(
        default=None,
        description=(
            "Secret token given to setWebhook; an incoming update without it is refused. Unset refuses every incoming "
            "update."
        ),
    )
    api_base_url: str = Field(
        default="https://api.telegram.org",
        description="Origin of the Telegram Bot API; change it only to point at a test stand-in.",
    )
    http_timeout_seconds: float = Field(
        default=30, gt=0, description="Longest one call to Telegram may take, in seconds."
    )
    option_tap_ttl_seconds: int = Field(
        default=86_400,
        gt=0,
        description=(
            "Seconds the options of a notification stay tappable; a question with options uses its own answer deadline "
            "instead."
        ),
    )
    dedupe_ttl: int = Field(
        default=172_800,
        gt=0,
        description="Seconds a refused media message is remembered so a repeated delivery of it is not answered twice.",
    )

    @field_validator("allowed_recipients", mode="before")
    @classmethod
    def _parse_allowed_recipients(cls, value: object) -> object:
        """Parse the allowlist from a JSON list (bracketed string), a comma-separated string, or a list.

        Entries must be strings, stripped, empties dropped. Any other shape raises
        loudly.
        """
        if isinstance(value, str):
            stripped = value.strip()
            # JSON text opening with "[" parses to a list or raises loudly.
            value = json.loads(stripped) if stripped.startswith("[") else stripped.split(",")
        if not isinstance(value, list):
            raise ValueError("allowed_recipients must be a comma-separated string or a list of chat addresses")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
        entries: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("allowed_recipients entries must be strings")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
            entry = item.strip()
            if entry:
                entries.append(entry)
        return entries


class TelegramCorrelationSettings(RedisConnectionSettings):
    """The Redis connection the correlation store uses.

    Field names come from :class:`RedisConnectionSettings` under this prefix
    (``CHANNEL_TELEGRAM_REDIS_URL`` etc.) — the plugin owns its own keys and
    connection.
    """

    model_config = SettingsConfigDict(env_prefix="CHANNEL_TELEGRAM_")


@settings_cache
def telegram_settings() -> TelegramSettings:
    """Return the process-cached :class:`TelegramSettings`."""
    return TelegramSettings()


@settings_cache
def telegram_correlation_settings() -> TelegramCorrelationSettings:
    """Return the process-cached :class:`TelegramCorrelationSettings`."""
    return TelegramCorrelationSettings()


def bot_numeric_id(token: str) -> str:
    """The bot's numeric id — the token's ``<digits>:<secret>`` prefix.

    A token with no ``:`` or a non-numeric prefix is malformed and raises loudly.
    """
    prefix, sep, _ = token.partition(":")
    if not sep or not prefix.isdigit():
        raise ValueError("CHANNEL_TELEGRAM_BOT_TOKEN is malformed; expected '<numeric bot id>:<secret>'")
    return prefix
