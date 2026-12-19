"""``TAI_MODEL_CALL_*`` config for the model call: its default step bound, its pause index's Redis, its chained wait."""

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class ModelCallRedisSettings(RedisConnectionSettings):
    """The Redis of the model call's pause index.

    Connection values come from ``TAI_MODEL_CALL_REDIS_*``, or the shared ``TAI_DEFAULT_REDIS_URL``; with neither
    a model call cannot pause and an async ask inside one is refused.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_MODEL_CALL_")
    env_prefix_owned: ClassVar[bool] = True

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the model call's pause index; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither "
            "set a model call cannot pause, so an async ask inside one is refused."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the model call's pause index Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies "
            "when unset."
        ),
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


@settings_cache
def model_call_redis_settings() -> ModelCallRedisSettings:
    """The cached pause-index Redis settings, re-read on a settings reload."""
    return ModelCallRedisSettings()


@settings_cache
def model_call_settings() -> ModelCallSettings:
    """The cached model-call settings, re-read on a settings reload."""
    return ModelCallSettings()
