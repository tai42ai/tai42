"""Pydantic-settings for the marketplace client.

:class:`MarketplaceSettings` (``MARKETPLACE_*``) carries the registry endpoint plus
the advisory-poll knobs. The ``marketplace_installs`` attribution table lives in
the skeleton component's bound database, resolved through the central registry.

The advisory poll is the ONLY background outbound call this feature makes, and
it is a visible, documented setting: ``MARKETPLACE_ADVISORIES_POLL`` defaults to
on, the startup log names the polled URL, and one env var turns it off. Nothing
else is ever sent to the registry without an explicit operator request.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.access_control.identity import ReadinessTarget
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_configured, component_store_settings
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_skeleton.db.discovery import SKELETON_COMPONENT


class MarketplaceSettings(TaiBaseSettings):
    """``MARKETPLACE_*`` — the registry endpoint and the advisory-poll knobs."""

    model_config = SettingsConfigDict(env_prefix="MARKETPLACE_")

    url: str = Field(
        default="https://marketplace.mgmt.tai42.ai", description="Base URL of the marketplace registry's public API."
    )

    advisories_poll: bool = Field(
        default=True,
        description=(
            "Whether security advisories for the installed plugins are fetched from the marketplace in the background; "
            "install-time advisory checks always run."
        ),
    )

    advisories_interval_s: int = Field(
        default=3600,
        gt=0,
        description="Seconds between advisory fetches, and the most stale the served advisories may be.",
    )

    request_timeout_s: float = Field(default=15, gt=0, description="Seconds one marketplace registry request may take.")


@settings_cache
def marketplace_settings() -> MarketplaceSettings:
    """Return the process-cached :class:`MarketplaceSettings`."""
    return MarketplaceSettings()


def readiness_targets() -> list[ReadinessTarget]:
    """The install-attribution store's database, when it is configured."""
    if not component_store_configured(SKELETON_COMPONENT):
        return []
    return [ReadinessTarget("marketplace", PostgresClient, component_store_settings(SKELETON_COMPONENT))]
