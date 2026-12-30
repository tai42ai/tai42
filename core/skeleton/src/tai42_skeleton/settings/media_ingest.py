"""``MEDIA_INGEST_*`` config for how long served media is kept: the pending life and the reaper's cadence."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class MediaRetentionSettings(TaiBaseSettings):
    """``MEDIA_INGEST_*`` settings: the pending TTL, the reaper cadence."""

    model_config = SettingsConfigDict(env_prefix="MEDIA_INGEST_")

    reaper_interval_seconds: int = Field(
        default=300, gt=0, description="Seconds between passes that delete expired uploaded media."
    )

    pending_ttl_seconds: int = Field(
        default=900,
        gt=0,
        description="Seconds an uploaded file not yet attached to a message is kept before it is deleted.",
    )


@settings_cache
def media_retention_settings() -> MediaRetentionSettings:
    """The cached ``MediaRetentionSettings`` for this process."""
    return MediaRetentionSettings()
