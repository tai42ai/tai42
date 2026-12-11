"""The plugin's own configuration — the ``TAI_IDENTITY_*`` env namespace.

The provider owns its backing store, so it owns the store's configuration: the Redis
connection it reaches and the key namespace its identity records live under. The
contract injects no connection handle or key prefix — a provider reads them from its
own settings — so this module is where the Redis identity provider names them.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class RedisIdentityConnectionSettings(RedisConnectionSettings):
    """The provider's Redis connection, composed from the kit connection shape.

    Token validation runs on every request, so the connection tunes a short socket
    read timeout plus timeout-retry: a black-holed Redis fails fast instead of hanging
    the auth path. Connection values come from the ``TAI_IDENTITY_`` env
    (``TAI_IDENTITY_REDIS_URL`` …), falling back to ``TAI_DEFAULT_REDIS_URL`` when
    unset; only the resilience defaults are set here.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_IDENTITY_")

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the identity store; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set no "
            "identity store is configured."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the identity store Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when unset."
        ),
    )
    socket_connect_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds a connect to the identity store Redis may take before the operation fails.",
    )
    socket_timeout: float | None = Field(
        default=5,
        description="Seconds one identity store Redis command may wait for its reply before the operation fails.",
    )
    retry_on_timeout: bool = Field(
        default=True,
        description=(
            "Whether an identity store Redis command that times out is retried; with no retry attempts set, once."
        ),
    )


class RedisIdentitySettings(TaiBaseSettings):
    """``TAI_IDENTITY_*`` configuration for the Redis identity provider."""

    model_config = SettingsConfigDict(env_prefix="TAI_IDENTITY_")

    key_prefix: str = Field(default="ac:key:", description="Prefix of every Redis key holding an identity record.")

    # Infra: the Redis connection is composed from the kit (a field, not a base), so this
    # config declares no connection fields of its own.
    redis: RedisIdentityConnectionSettings = Field(default_factory=RedisIdentityConnectionSettings)


@settings_cache
def redis_identity_settings() -> RedisIdentitySettings:
    """Return the process-wide :class:`RedisIdentitySettings`, cached after first load."""
    return RedisIdentitySettings()
