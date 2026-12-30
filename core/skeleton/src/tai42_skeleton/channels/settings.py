"""``CHANNELS_*`` config for the channel delivery surfaces the skeleton hosts.

The internal notifications feed and the send-receipt index live on the interactions
Redis (``interactions_settings().redis`` and ``.key_prefix``); their retention and size
bounds are channel concerns and are declared here.
"""

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class ChannelsSettings(TaiBaseSettings):
    """Channel delivery settings: the notifications feed bounds, the send-receipt index TTL and the probe interval."""

    model_config = SettingsConfigDict(env_prefix="CHANNELS_")
    env_prefix_owned: ClassVar[bool] = True

    notifications_feed_max: int = Field(
        default=1000,
        gt=0,
        description=(
            "Most entries kept in each notifications feed, a reader's own and the deployment-wide one; the oldest are "
            "dropped as new ones arrive."
        ),
    )

    notifications_feed_ttl_seconds: int = Field(
        default=30 * 86400,
        gt=0,
        description=(
            "Seconds a reader's own notifications feed is kept after its last entry; the deployment-wide feed never "
            "expires."
        ),
    )

    send_receipt_index_ttl_seconds: int = Field(
        default=86400,
        gt=0,
        description=(
            "Seconds a sent message stays linked to its run, so a delivery receipt arriving later is recorded on that "
            "run."
        ),
    )

    probe_interval_seconds: int = Field(
        default=300,
        gt=0,
        description="Seconds between two checks a channel makes of whether each connection it serves still stands.",
    )


@settings_cache
def channels_settings() -> ChannelsSettings:
    """The cached :class:`ChannelsSettings` for this process."""
    return ChannelsSettings()
