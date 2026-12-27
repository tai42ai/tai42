"""``TAI_MODEL_CALL_*`` config for the model call: its step bound, its Redis, its chained wait, its hold on a thread."""

from typing import ClassVar

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class ModelCallRedisSettings(RedisConnectionSettings):
    """The Redis of the model call's pause index and of its threads' drive leases.

    Connection values come from ``TAI_MODEL_CALL_REDIS_*``, or the shared ``TAI_DEFAULT_REDIS_URL``; with neither
    a model call cannot pause, an async ask inside one is refused, and on a deployment with more than one worker so
    is a thread.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_MODEL_CALL_")
    env_prefix_owned: ClassVar[bool] = True

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the model call's pause index and threads; unset falls back to TAI_DEFAULT_REDIS_URL, and "
            "with neither set a model call cannot pause, so an async ask inside one is refused, and a thread on a "
            "deployment with more than one worker is refused."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the model call's Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when unset."
        ),
    )

    socket_connect_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds a connect to the model call's Redis may take before the operation fails.",
    )
    socket_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds one command to the model call's Redis may wait for its reply before the operation fails.",
    )


class ModelCallSettings(TaiBaseSettings):
    """The model call's own settings."""

    model_config = SettingsConfigDict(env_prefix="TAI_MODEL_CALL_")
    env_prefix_owned: ClassVar[bool] = True

    default_max_steps: int = Field(
        default=50,
        gt=0,
        description="Model requests one model call may make when the call sets no max_steps.",
    )
    chained_park_horizon_cap_hours: int = Field(
        default=24 * 7,
        gt=0,
        description=(
            "Longest a model call waits paused on a nested run's answer, in hours; the nearer of this, the nested "
            "question's deadline and the thread's retention applies."
        ),
    )
    thread_lease_seconds: int = Field(
        default=60,
        gt=0,
        description=(
            "Seconds a worker's hold on a model call's thread stays valid without a refresh; only after it lapses may "
            "another worker drive the thread."
        ),
    )
    thread_lease_refresh_seconds: int = Field(
        default=20,
        gt=0,
        description="Seconds between refreshes of a worker's hold on a thread; must be below the thread lease.",
    )

    @model_validator(mode="after")
    def _refresh_stays_under_the_thread_lease(self) -> "ModelCallSettings":
        """Refuse a refresh interval at or above the thread lease.

        A running drive's lease would lapse between refreshes and another worker would drive the thread beside it.
        """
        if self.thread_lease_refresh_seconds >= self.thread_lease_seconds:
            raise ValueError(
                f"TAI_MODEL_CALL_THREAD_LEASE_REFRESH_SECONDS ({self.thread_lease_refresh_seconds}) must be below "
                f"TAI_MODEL_CALL_THREAD_LEASE_SECONDS ({self.thread_lease_seconds})"
            )
        return self


@settings_cache
def model_call_redis_settings() -> ModelCallRedisSettings:
    """The cached pause-index Redis settings, re-read on a settings reload."""
    return ModelCallRedisSettings()


@settings_cache
def model_call_settings() -> ModelCallSettings:
    """The cached model-call settings, re-read on a settings reload."""
    return ModelCallSettings()
