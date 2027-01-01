"""The deployment defaults of the per-person settings: the limits, the reaches and publishing without going live.

Sharing with everyone is on for every person with no override of it, whatever the deployment.
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache

#: What a person's sessions reach: the network, or the platform's tools alone.
NetworkReach = Literal["open", "tools-only"]

#: What a person's agents may ask of their environment: packages or an image, or the kind's base image alone.
EnvironmentReach = Literal["base", "custom"]


#: The longest lifetime a setting admits, a hundred years: a session's end stays a date the calendar holds.
LIFETIME_SECONDS_MAX: Final = 100 * 365 * 24 * 60 * 60

#: Whether a person with no override may share a thing with the whole deployment.
SHARE_WITH_EVERYONE_DEFAULT: Final = True


class PersonSettingsDefaults(TaiBaseSettings):
    """The value of each per-person setting for every person with no override of it.

    Hot: every seam reads the settings at its use, so a reload takes effect at the next one.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_")

    sessions_max_open_per_person: int = Field(
        default=5, gt=0, description="The most sessions a person may hold that are not closed."
    )
    agents_max_per_person: int = Field(default=20, gt=0, description="The most agent templates a person may own.")
    sessions_max_lifetime_seconds: int = Field(
        default=604800,
        gt=0,
        le=LIFETIME_SECONDS_MAX,
        description="The longest a session may run in total, in seconds.",
    )
    sessions_network_reach: NetworkReach = Field(
        default="open",
        description="What a person's sessions reach: `open` the network, `tools-only` the platform's tools alone.",
    )
    agents_environment_reach: EnvironmentReach = Field(
        default="custom",
        description=(
            "What a person's agents may ask of their environment: `custom` packages or one of the deployment's "
            "images, `base` the kind's base image as it is."
        ),
    )
    publications_max_per_person: int = Field(
        default=20, gt=0, description="The most publications a person may own, of every kind."
    )
    publications_max_apps_per_person: int = Field(
        default=5, gt=0, description="The most publications of the kind `app` a person may own."
    )
    publications_max_version_bytes: int = Field(
        default=268435456,
        gt=0,
        description=(
            "The most bytes the files of one version of a publication may hold: the deployment's largest version, "
            "which no person's own limit may pass."
        ),
    )
    publications_not_live_per_person: bool = Field(
        default=False, description="Whether a person may publish a version without going live with it."
    )


@settings_cache
def person_settings_defaults() -> PersonSettingsDefaults:
    """The cached per-person settings defaults, rebuilt after every settings reset."""
    return PersonSettingsDefaults()


__all__ = [
    "LIFETIME_SECONDS_MAX",
    "SHARE_WITH_EVERYONE_DEFAULT",
    "EnvironmentReach",
    "NetworkReach",
    "PersonSettingsDefaults",
    "person_settings_defaults",
]
