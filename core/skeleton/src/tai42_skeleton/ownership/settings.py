"""``TAI_OWNERSHIP_VIEW_*`` and ``TAI_OWNERSHIP_COMPLETE_*``: the view's page, the completer's interval and lock."""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class OwnershipViewSettings(TaiBaseSettings):
    """``TAI_OWNERSHIP_VIEW_*``: the rows one page of the existence view answers."""

    model_config = SettingsConfigDict(env_prefix="TAI_OWNERSHIP_VIEW_")

    page_size: int = Field(default=100, gt=0)


@settings_cache
def ownership_view_settings() -> OwnershipViewSettings:
    """Return the process-cached :class:`OwnershipViewSettings`."""
    return OwnershipViewSettings()


class OwnershipCompleteRedisSettings(RedisConnectionSettings):
    """The Redis connection the ownership completer's one-at-a-time lock is taken on.

    Connection values come from the ``TAI_OWNERSHIP_COMPLETE_REDIS_*`` env, or the shared ``TAI_DEFAULT_REDIS_URL``.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_OWNERSHIP_COMPLETE_")
    env_prefix_owned: ClassVar[bool] = True


class OwnershipCompleteSettings(TaiBaseSettings):
    """``TAI_OWNERSHIP_COMPLETE_*``: how often the ownership completer takes the acts owed, and where its lock is."""

    model_config = SettingsConfigDict(env_prefix="TAI_OWNERSHIP_COMPLETE_")

    interval_seconds: int = Field(default=60, gt=0)
    redis: OwnershipCompleteRedisSettings = Field(default_factory=OwnershipCompleteRedisSettings)


@settings_cache
def ownership_complete_settings() -> OwnershipCompleteSettings:
    """Return the process-cached :class:`OwnershipCompleteSettings`."""
    return OwnershipCompleteSettings()
