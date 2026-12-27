"""Slack channel settings.

Two env groups under the ``CHANNEL_SLACK_`` prefix: channel credentials and
recipient policy (``SlackSettings``) and the correlation-store connection
(``SlackRedisSettings``). Both are reached through ``settings_cache`` accessors,
so a settings reset drops them and a rotated token/secret is picked up on the
next call. A caller-requested recipient must be on ``allowed_recipients`` (unlisted
refused loudly, fail closed) else ``default_recipient``. Fields default unset so
importing never demands config; the kit's ``require``/``require_secret`` raise
loudly at use, naming the missing env var.
"""

from __future__ import annotations

import json
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import NoDecode, SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class SlackSettings(TaiBaseSettings):
    """Slack channel configuration (``CHANNEL_SLACK_*`` env)."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_SLACK_")

    bot_token: SecretStr | None = Field(
        default=None,
        description=(
            "Slack bot token (xoxb-…) with the chat:write scope, used to send messages, and the users:read scope, "
            "used to read a person's time zone."
        ),
    )
    signing_secret: SecretStr | None = Field(
        default=None, description="Slack signing secret that verifies incoming Events API requests."
    )
    bot_user_id: str | None = Field(
        default=None,
        description=(
            "The Slack app's own bot user id (U…), used to ignore its own messages. Required only when a bridge route "
            "targets Slack."
        ),
    )
    allowed_recipients: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Conversation ids (C… or D…) a caller may ask to send to; any other is refused. Comma-separated or a JSON "
            "list."
        ),
    )
    default_recipient: str | None = Field(
        default=None,
        description=(
            "Conversation id a question goes to when the caller names none; not checked against the allowed list. "
            "Unset with no recipient named fails the delivery."
        ),
    )
    api_base_url: str = Field(
        default="https://slack.com/api",
        description="Origin of the Slack Web API; change it only to point at a test stand-in.",
    )
    http_timeout_seconds: float = Field(default=30, gt=0, description="Longest one call to Slack may take, in seconds.")
    dedupe_ttl: int = Field(
        default=172_800,
        gt=0,
        description="Seconds a handled Slack event is remembered so a repeated delivery of it is not handled twice.",
    )

    @field_validator("allowed_recipients", mode="before")
    @classmethod
    def _parse_allowed_recipients(cls, value: object) -> object:
        """Parse the allowlist from a JSON list (bracketed string), a comma-separated string, or a list.

        String items are stripped and empties dropped; a non-string item passes through so item validation
        raises.
        """
        if isinstance(value, str):
            stripped = value.strip()
            value = json.loads(stripped) if stripped.startswith("[") else stripped.split(",")
        if isinstance(value, list):
            normalized: list[object] = []
            for item in value:
                if isinstance(item, str):
                    item = item.strip()
                    if not item:
                        continue
                normalized.append(item)
            return normalized
        raise ValueError("allowed_recipients must be a comma-separated string or a list")


class SlackRedisSettings(RedisConnectionSettings):
    """The correlation store connection — ``CHANNEL_SLACK_REDIS_URL`` plus the inherited tuning fields."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_SLACK_")


@settings_cache
def slack_settings() -> SlackSettings:
    """Return the cached :class:`SlackSettings` instance."""
    return SlackSettings()


@settings_cache
def slack_redis_settings() -> SlackRedisSettings:
    """Return the cached :class:`SlackRedisSettings` instance."""
    return SlackRedisSettings()
