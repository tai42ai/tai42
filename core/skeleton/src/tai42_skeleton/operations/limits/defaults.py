"""The deployment defaults of the five per-person settings: the four limits and the network reach."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache

#: What a person's sessions reach: the network, or the platform's tools alone.
NetworkReach = Literal["open", "tools-only"]


def idle_shutdown_exceeds_lifetime(idle_shutdown_seconds: int, max_lifetime_seconds: int) -> bool:
    """Whether an idle shutdown exceeds the lifetime in effect with it: a pair no default or override may set."""
    return idle_shutdown_seconds > max_lifetime_seconds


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
        default=604800, gt=0, description="The longest a session may run in total, in seconds."
    )
    sessions_idle_shutdown_seconds: int = Field(
        default=1800, gt=0, description="How long a session may sit idle before it sleeps, in seconds."
    )
    sessions_network_reach: NetworkReach = Field(
        default="open",
        description="What a person's sessions reach: `open` the network, `tools-only` the platform's tools alone.",
    )

    @model_validator(mode="after")
    def _idle_shutdown_within_lifetime(self) -> Self:
        idle = self.sessions_idle_shutdown_seconds
        lifetime = self.sessions_max_lifetime_seconds
        if idle_shutdown_exceeds_lifetime(idle, lifetime):
            raise ValueError(
                f"TAI_SESSIONS_IDLE_SHUTDOWN_SECONDS ({idle}) must not exceed "
                f"TAI_SESSIONS_MAX_LIFETIME_SECONDS ({lifetime})"
            )
        return self


@settings_cache
def person_settings_defaults() -> PersonSettingsDefaults:
    """The cached per-person settings defaults, rebuilt after every settings reset."""
    return PersonSettingsDefaults()


__all__ = ["NetworkReach", "PersonSettingsDefaults", "idle_shutdown_exceeds_lifetime", "person_settings_defaults"]
