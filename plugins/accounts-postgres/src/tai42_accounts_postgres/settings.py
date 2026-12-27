"""Plugin behavior config — the ``TAI_ACCOUNTS_*`` env namespace.

``AccountsSettings`` (``TAI_ACCOUNTS_*``) carries the session/invite lifetimes,
login-throttle knobs, argon2 concurrency bound, the Redis key namespace, and the
Redis connection the login throttle rides. The plugin owns its backing stores, so it
owns their configuration: the Postgres connection resolves through the central
database registry from the component's binding
(``TAI_DB_BINDING_TAI42_ACCOUNTS_POSTGRES``), and the Redis connection is composed
here from the ``TAI_ACCOUNTS_`` env — the contract injects no connection handle.
"""

from __future__ import annotations

import logging
import os

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.db import component_store_settings
from tai42_kit.settings import TaiBaseSettings, settings_cache

logger = logging.getLogger(__name__)

# argon2-verify concurrency default = this multiple of the CPU count.
_HASH_CONCURRENCY_CPU_MULTIPLE = 2


def _default_hash_concurrency() -> int:
    """A small multiple of the CPU count, falling to a loud floor when ``os.cpu_count()`` returns ``None``."""
    cpu = os.cpu_count()
    if cpu is not None:
        return _HASH_CONCURRENCY_CPU_MULTIPLE * cpu
    logger.warning(
        "os.cpu_count() returned None; defaulting login_hash_concurrency to the floor of %d",
        _HASH_CONCURRENCY_CPU_MULTIPLE,
    )
    return _HASH_CONCURRENCY_CPU_MULTIPLE


class AccountsRedisConnectionSettings(RedisConnectionSettings):
    """The login throttle's Redis connection, composed from the kit connection shape.

    The throttle rides the login path, so the connection tunes a short socket read
    timeout plus timeout-retry: a black-holed Redis fails the login fast rather than
    hanging it. Connection values come from the ``TAI_ACCOUNTS_`` env
    (``TAI_ACCOUNTS_REDIS_URL`` …), falling back to ``TAI_DEFAULT_REDIS_URL`` when
    unset; only the resilience defaults are set here.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_ACCOUNTS_")

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the sign-in throttle; unset falls back to TAI_DEFAULT_REDIS_URL. Sign-in needs one of "
            "them: without Redis every password sign-in fails, and the readiness check probes it."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the login throttle Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when unset."
        ),
    )
    socket_connect_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds a connect to the login throttle Redis may take before the operation fails.",
    )
    socket_timeout: float | None = Field(
        default=5,
        description="Seconds one login throttle Redis command may wait for its reply before the operation fails.",
    )
    retry_on_timeout: bool = Field(
        default=True,
        description=(
            "Whether a login throttle Redis command that times out is retried; with no retry attempts set, once."
        ),
    )


class AccountsSettings(TaiBaseSettings):
    """``TAI_ACCOUNTS_*`` behavior config for the accounts plugin."""

    model_config = SettingsConfigDict(env_prefix="TAI_ACCOUNTS_")

    # Infra: the login-throttle Redis connection is composed from the kit (a field, not
    # a base), so this config declares no connection fields of its own.
    redis: AccountsRedisConnectionSettings = Field(default_factory=AccountsRedisConnectionSettings)

    session_idle_seconds: int = Field(
        default=86400, description="Seconds a login session stays valid without use; each use restarts the window."
    )
    session_absolute_seconds: int = Field(
        default=2592000, description="Longest a login session lives in seconds from sign-in, however often it is used."
    )

    invite_ttl_seconds: int = Field(
        default=259200, description="Seconds an unused invite stays valid after it is created."
    )

    login_backoff_threshold: int = Field(
        default=5,
        description=(
            "Failed sign-ins in a row to one account after which each further failed one is answered with a wait, "
            "which grows. The wait never refuses a correct password, so nobody can lock an owner out by failing on "
            "their account; a successful sign-in resets the count."
        ),
    )
    login_backoff_cap_seconds: int = Field(
        default=900,
        description=(
            "Longest wait in seconds a failed sign-in to one account is answered with; it never refuses a correct "
            "password."
        ),
    )
    login_ip_max_attempts: int = Field(
        default=30,
        description=(
            "Failed sign-ins one address may make within the window; past it each further failed one is answered "
            "with a wait to the window's end, which never refuses a correct password."
        ),
    )
    login_ip_window_seconds: int = Field(
        default=900, description="Length in seconds of the window the failed sign-ins of one address are counted in."
    )

    login_hash_concurrency: int = Field(
        default_factory=_default_hash_concurrency,
        description=(
            "Most password checks run at once; a sign-in past it waits, then is refused with 503. Unset uses a small "
            "multiple of the CPU count."
        ),
    )
    login_hash_wait_seconds: float = Field(
        default=2.0, description="Seconds a sign-in waits for a free password-check slot before it is refused with 503."
    )

    redis_key_prefix: str | None = Field(
        default=None,
        description=(
            "Prefix of every Redis key the accounts plugin writes, so deployments sharing one Redis stay apart; unset "
            "derives it from the database name. Deployments sharing both a Redis and a database must set distinct "
            "values."
        ),
    )

    @property
    def key_prefix(self) -> str:
        """The resolved Redis namespace segment: the explicit override, else the bound database's name.

        Falling back to the database name requires the store be configured.
        """
        if self.redis_key_prefix is not None:
            return self.redis_key_prefix
        from tai42_accounts_postgres.db import COMPONENT

        return component_store_settings(COMPONENT).pg_db


@settings_cache
def accounts_settings() -> AccountsSettings:
    """Return the process-wide :class:`AccountsSettings`, cached after first load."""
    return AccountsSettings()
