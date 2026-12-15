"""WhatsApp channel settings.

A ``TaiBaseSettings`` subclass reading the ``CHANNEL_WHATSAPP_`` env group
through accessors cached by ``tai42_kit.settings.settings_cache`` (dropped on a
soft restart). ``CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS`` whitelists
caller-requested destinations for ask. The access token, app secret, and
verify token are ``SecretStr`` (never in a repr/log/traceback); the plaintext is
read only at the Bearer-auth and signature-HMAC seams.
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
    """The WhatsApp channel's ``CHANNEL_WHATSAPP_`` settings: Graph API credentials, recipient policy, dedupe."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_WHATSAPP_")

    access_token: SecretStr | None = Field(
        default=None, description="Meta Graph API access token used to send messages; one token can serve many numbers."
    )
    app_secret: SecretStr | None = Field(
        default=None, description="Meta app secret that verifies the signature of incoming webhook requests."
    )
    verify_token: SecretStr | None = Field(
        default=None, description="Token Meta echoes back when it verifies the webhook URL."
    )
    api_base_url: str = Field(
        default="https://graph.facebook.com/v23.0",
        description="Origin of the Meta Graph API, with its version; change it only to point at a test stand-in.",
    )
    default_phone_number_id: str | None = Field(
        default=None, description="Phone number id messages are sent from when the route names no sender."
    )
    waba_id: str | None = Field(
        default=None,
        description="WhatsApp Business Account id that owns the forms (WhatsApp Flows); needed only to send forms.",
    )
    flow_private_key: SecretStr | None = Field(
        default=None,
        description=(
            "RSA-2048 private key (PEM) that decrypts the requests of forms that call back to this server. Needed only "
            "for such forms; register its public key for the sending number through the admin /flow-encryption route."
        ),
    )
    flow_private_key_passphrase: SecretStr | None = Field(
        default=None, description="Passphrase of flow_private_key, when the key is encrypted."
    )
    flow_endpoint_uri: str | None = Field(
        default=None,
        description=(
            "Public HTTPS URL of this server's form data endpoint ({public base}/api/channels/whatsapp/flow-data), "
            "given to Meta for forms that call back. Needed only for such forms."
        ),
    )
    allowed_recipients: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "WhatsApp ids a caller may ask to send a question to; any other is refused. Comma-separated or a JSON list."
        ),
    )
    http_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="Longest one call to the Graph API, or one forward of an answer, may take, in seconds.",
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
