"""Twilio channel settings.

A ``TaiBaseSettings`` subclass reading the ``CHANNEL_TWILIO_`` env group through
accessors cached by ``tai42_kit.settings.settings_cache`` (dropped on a soft
restart). ``CHANNEL_TWILIO_ALLOWED_RECIPIENTS`` whitelists caller-requested
destinations; ``CHANNEL_TWILIO_DEFAULT_RECIPIENT`` is used when none is
requested. A number's account SID, auth token and address are its connection's, never a
setting: ``CHANNEL_TWILIO_DEFAULT_CONNECTION`` names the connection a send with no sender uses.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import NoDecode, SettingsConfigDict
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, read_string_list, settings_cache


class TwilioSettings(TaiBaseSettings):
    """The ``CHANNEL_TWILIO_`` env settings group for the Twilio channel."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_TWILIO_")

    default_connection: str | None = Field(
        default=None,
        description="Id of the connection a message goes out from when its sender is not given, "
        "as `tai connections list` prints it.",
    )
    allowed_recipients: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Numbers a caller may ask to send to; any other is refused. Comma-separated or a JSON list.",
    )
    default_recipient: str | None = Field(
        default=None,
        description="Number a message goes to when the caller names none; not checked against the allowed list.",
    )
    api_base_url: str = Field(
        default="https://api.twilio.com/2010-04-01",
        description="Origin of the Twilio REST API; change it only to point at a test stand-in.",
    )
    http_timeout_seconds: float = Field(
        default=30.0, gt=0, description="Longest one call to Twilio may take, in seconds."
    )
    dedupe_ttl: int = Field(
        default=172_800,
        gt=0,
        description="Seconds a handled incoming message id is remembered so a repeated delivery of it is ignored.",
    )

    @field_validator("allowed_recipients", mode="before")
    @classmethod
    def _parse_allowed_recipients(cls, value: object) -> list[str]:
        return read_string_list(value)


@settings_cache
def twilio_settings() -> TwilioSettings:
    """The cached Twilio channel settings."""
    return TwilioSettings()


class TwilioRedisSettings(RedisConnectionSettings):
    """Connection for the plugin-owned correlation store (``CHANNEL_TWILIO_REDIS_URL`` etc.)."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_TWILIO_")


@settings_cache
def twilio_redis_settings() -> TwilioRedisSettings:
    """The cached Twilio correlation-store Redis settings."""
    return TwilioRedisSettings()


def require_delivery_setting(value: str | None, env_name: str) -> str:
    """The configured value an outbound send needs, checked before any network work.

    Raises ``ChannelDeliveryError`` (naming only the env var) when unset.
    """
    if not value:
        raise ChannelDeliveryError(f"Twilio channel is not configured: set {env_name}.")
    return value
