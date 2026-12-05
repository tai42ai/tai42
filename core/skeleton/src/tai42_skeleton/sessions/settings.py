"""The sessions' bounds and intervals, and the Redis connection their live stream and wake stream ride."""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class SessionsRedisSettings(RedisConnectionSettings):
    """The Redis connection of the sessions' live stream and commands' wake stream.

    Connection values come from the ``TAI_SESSIONS_REDIS_*`` env, or the shared ``TAI_DEFAULT_REDIS_URL``.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_SESSIONS_")
    env_prefix_owned: ClassVar[bool] = True

    redis_url: str | None = None
    redis_max_connections: int | None = 20


class SessionsSettings(TaiBaseSettings):
    """The ``TAI_SESSIONS_`` bounds and intervals. Hot: every reader reads them at its use."""

    model_config = SettingsConfigDict(env_prefix="TAI_SESSIONS_")

    stream_maxlen: int = Field(default=1000, gt=0, description="The entries a session's live stream keeps.")
    stream_block_seconds: float = Field(
        default=5, gt=0, description="The longest one read of a session's stream blocks, in seconds."
    )
    lease_seconds: int = Field(default=120, gt=0, description="The length of a holder's lease on a session.")
    stop_seconds: float = Field(
        default=10,
        gt=0,
        description=(
            "How long a worker's stop waits for its holders to end their current acts before it ends their tasks, "
            "in seconds."
        ),
    )
    reap_interval_seconds: int = Field(default=60, gt=0, description="The interval of the sessions' walk.")
    retention_seconds: int = Field(
        default=2592000, gt=0, description="How long an ended session stays before it is removed, in seconds."
    )
    event_result_max_bytes: int = Field(
        default=1048576, gt=0, description="The bound of a background.finished event's result, in bytes."
    )
    ask_expiry_seconds: int = Field(
        default=86400, gt=0, description="How long a session's ask waits where its raiser names no expiry, in seconds."
    )
    input_wait_max_seconds: int = Field(
        default=3600,
        gt=0,
        description="The longest a run's read of the turn its input started waits for the turn's state, in seconds.",
    )
    redis: SessionsRedisSettings = Field(default_factory=SessionsRedisSettings)


class ToolSearchSettings(TaiBaseSettings):
    """The ``TAI_TOOLS_`` bound of a session's tool search."""

    model_config = SettingsConfigDict(env_prefix="TAI_TOOLS_")

    search_max_results: int = Field(default=10, gt=0, description="The entries a tool search answers by default.")


@settings_cache
def sessions_settings() -> SessionsSettings:
    """The cached sessions settings, rebuilt after every settings reset."""
    return SessionsSettings()


@settings_cache
def tool_search_settings() -> ToolSearchSettings:
    """The cached tool-search settings, rebuilt after every settings reset."""
    return ToolSearchSettings()


__all__ = [
    "SessionsRedisSettings",
    "SessionsSettings",
    "ToolSearchSettings",
    "sessions_settings",
    "tool_search_settings",
]
