"""``WEBHOOK_INGRESS_*`` config for the public ``universal_webhook`` route.

The public webhook ingress reads an untrusted body and query string into memory
and parses hostile content types, so both are bounded by a settings cap.
"""

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class WebhookIngressSettings(TaiBaseSettings):
    """``WEBHOOK_INGRESS_*`` config bounding the public ``universal_webhook`` route's read size."""

    model_config = SettingsConfigDict(env_prefix="WEBHOOK_INGRESS_", frozen=True)

    max_body_bytes: int = Field(
        default=65536,
        gt=0,
        description=(
            "Largest body or query string in bytes the webhook endpoint accepts; a larger one is refused with 413."
        ),
    )


@settings_cache
def webhook_ingress_settings() -> WebhookIngressSettings:
    """Return the process-wide :class:`WebhookIngressSettings`, cached after first load."""
    return WebhookIngressSettings()
