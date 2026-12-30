"""WhatsApp channel settings.

A ``TaiBaseSettings`` subclass reading the ``CHANNEL_WHATSAPP_`` env group
through accessors cached by ``tai42_kit.settings.settings_cache`` (dropped on a
soft restart). They describe the deployment and its Meta app; a number's own values are
its connection's. Every secret is a ``SecretStr`` (never in a repr/log/traceback).
"""

from __future__ import annotations

import json
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import NoDecode, SettingsConfigDict
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class WhatsAppSettings(TaiBaseSettings):
    """The WhatsApp channel's ``CHANNEL_WHATSAPP_`` settings: the Meta app, recipient policy, dedupe."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_WHATSAPP_")

    app_id: str | None = Field(default=None, description="Id of the Meta app that numbers are signed up with.")
    app_secret: SecretStr | None = Field(
        default=None, description="Meta app secret that verifies the signature of incoming webhook requests."
    )
    verify_token: SecretStr | None = Field(
        default=None,
        description="Token Meta sends to verify the webhook URL; the channel checks it and echoes Meta's challenge.",
    )
    signup_config_id: str | None = Field(
        default=None,
        description=(
            "Id of the Meta app's sign-up configuration, which the sign-up dialog opens with; it decides whether the "
            "access token a sign-up yields expires."
        ),
    )
    default_connection: str | None = Field(
        default=None,
        description=(
            "Id of the WhatsApp connection messages are sent from when no route names a sender, as "
            "`tai connections list` prints it."
        ),
    )
    api_base_url: str = Field(
        default="https://graph.facebook.com/v23.0",
        description="Origin of the Meta Graph API, with its version; change it only to point at a test stand-in.",
    )
    flow_private_key: SecretStr | None = Field(
        default=None,
        description=(
            "RSA-2048 private key (PEM) that decrypts the requests of forms that call back to this server. Needed only "
            "for such forms; its public key is registered on each number as the number is connected."
        ),
    )
    flow_private_key_passphrase: SecretStr | None = Field(
        default=None, description="Passphrase of flow_private_key, when the key is encrypted."
    )
    allowed_recipients: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "WhatsApp ids a template send may reach when the recipient is not a known contact of the sending number; "
            "comma-separated or a JSON list. Questions and replies are not fenced by it."
        ),
    )
    http_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="Longest one call to the Graph API may take, in seconds.",
    )
    dedupe_ttl: int = Field(
        default=172_800,
        gt=0,
        description="Seconds a handled incoming message id is remembered so a repeated delivery of it is ignored.",
    )
    template_contact_window_days: int = Field(
        default=30,
        ge=0,
        description=(
            "Days after a contact last wrote in during which a template message may reach them without being on the "
            "allowed list; 0 allows template messages only to the allowed list."
        ),
        json_schema_extra={"own_of": "channel connection"},
    )

    @field_validator("allowed_recipients", mode="before")
    @classmethod
    def _parse_allowed_recipients(cls, value: object) -> object:
        """Normalize ``allowed_recipients`` from a list, a JSON string, or a comma-separated string.

        A list passes through; a string parses as JSON when it starts with ``[`` else
        splits on commas (items stripped, empties dropped); anything else is rejected
        loudly.
        """
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                items = json.loads(text)
                for item in items:
                    if not isinstance(item, str):
                        raise ValueError(f"allowed_recipients JSON list items must be strings, got {item!r}")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
                return [item for item in (part.strip() for part in items) if item]
            return [item for item in (part.strip() for part in text.split(",")) if item]
        raise ValueError("allowed_recipients must be a comma-separated string or a list")


@settings_cache
def whatsapp_settings() -> WhatsAppSettings:
    """The cached :class:`WhatsAppSettings` for this process."""
    return WhatsAppSettings()


class WhatsAppRedisSettings(RedisConnectionSettings):
    """Connection for the plugin-owned correlation store (``CHANNEL_WHATSAPP_REDIS_URL`` etc.)."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_WHATSAPP_")


@settings_cache
def whatsapp_redis_settings() -> WhatsAppRedisSettings:
    """The cached :class:`WhatsAppRedisSettings` for this process."""
    return WhatsAppRedisSettings()


def require_delivery_setting(value: str | None, env_name: str) -> str:
    """The configured value an outbound send needs; raises ``ChannelDeliveryError`` when unset.

    The error names only the env var. Checked before any network work.
    """
    if not value:
        raise ChannelDeliveryError(f"WhatsApp channel is not configured: set {env_name}.")
    return value


def require_delivery_secret(value: SecretStr | None, env_name: str) -> str:
    """The plaintext secret an outbound send needs; raises ``ChannelDeliveryError`` when unset.

    The error names only the env var, never the value.
    """
    secret = value.get_secret_value() if value is not None else ""
    if not secret:
        raise ChannelDeliveryError(f"WhatsApp channel is not configured: set {env_name}.")
    return secret
