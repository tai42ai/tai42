"""Celery backend settings — the ``CELERY_`` env group.

The RedBeat store's Redis connection is :class:`CeleryRedbeatRedisSettings`, the kit's
connection settings under ``CELERY_REDBEAT_``. The broker and the result backend take
their identity from their own URL strings (``broker_url`` / ``result_backend``, which may
name a non-Redis service); when such a URL is Redis, its connection behaviour (retry,
socket timeouts) comes from :class:`CeleryBrokerRedisOptions` (``CELERY_BROKER_*``) and
:class:`CeleryResultBackendRedisOptions` (``CELERY_RESULT_BACKEND_*``).

``tool_name_arg`` / ``task_timeout`` / ``manifest_key`` come from
:class:`~tai42_kit.backend.BackendDispatchSettings`, the fields every execution backend
dispatches tools by; the host shares ``manifest_key`` alone, which names the env var the
live manifest JSON is written into so preforked children inherit it.
``redbeat_schedule_key`` yields the exact ``redbeat::schedule`` zset key RedBeat maintains.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.backend import BackendDispatchSettings
from tai42_kit.clients import RedisConnectionOptions, RedisConnectionSettingsBase
from tai42_kit.settings import DefaultNamespaceMixin, TaiBaseSettings, settings_cache


class CeleryRedbeatRedisSettings(RedisConnectionSettingsBase):
    """The RedBeat store's Redis connection, composed from the kit connection shape under ``CELERY_REDBEAT_``.

    ``CELERY_REDBEAT_REDIS_URL`` / ``CELERY_REDBEAT_REDIS_MAX_CONNECTIONS`` fall back to
    the shared ``TAI_DEFAULT_*`` namespace when unset; the retry and the socket timeouts
    (``CELERY_REDBEAT_RETRY_ATTEMPTS``, ``CELERY_REDBEAT_RETRY_ON_TIMEOUT``,
    ``CELERY_REDBEAT_SOCKET_TIMEOUT``, ``CELERY_REDBEAT_SOCKET_CONNECT_TIMEOUT``) are read
    from ``CELERY_REDBEAT_*`` alone. The beat scheduler and the schedule tools both connect
    with it.
    """

    model_config = SettingsConfigDict(env_prefix="CELERY_REDBEAT_")

    # A running worker or beat keeps the address its app was built on at boot.
    redis_url: str | None = Field(
        default="redis://localhost:6379/0",
        description=(
            "Redis URL of the Celery schedule store (RedBeat); unset falls back to TAI_DEFAULT_REDIS_URL, and with "
            "neither set the default applies."
        ),
        json_schema_extra={"reload": "recycle"},
    )

    @property
    def address_given(self) -> bool:
        """Whether the store's address was set, by its own setting or the shared default, not left to this class's."""
        return "redis_url" in self.model_fields_set


class CeleryResultBackendRedisOptions(RedisConnectionOptions):
    """Connection behaviour of a Redis result backend (``CELERY_RESULT_BACKEND_*``).

    Read only when the result backend URL is Redis: the URL is the backend's whole
    identity, and these options are its retry and socket timeouts. A knob left unset keeps
    celery's own default.
    """

    model_config = SettingsConfigDict(env_prefix="CELERY_RESULT_BACKEND_")


class CeleryBrokerRedisOptions(RedisConnectionOptions):
    """Connection behaviour of a Redis broker (``CELERY_BROKER_*``), its read and its write side alike.

    Read only when a broker URL is Redis: the URL is the broker's whole identity, and these
    options are its retry and socket timeouts. A knob left unset keeps kombu's own default.
    The reads kombu polls (a worker's task and fanout reads, a control command's reply
    read) are never retried: a drop there raises.
    """

    model_config = SettingsConfigDict(env_prefix="CELERY_BROKER_")


class CelerySettings(BackendDispatchSettings, DefaultNamespaceMixin, TaiBaseSettings):
    """The Celery backend's ``CELERY_`` settings: broker, result backend, RedBeat store, and pool size."""

    model_config = SettingsConfigDict(env_prefix="CELERY_")

    # The broker and the result backend fall back to the shared
    # ``TAI_DEFAULT_REDIS_URL`` when their ``CELERY_*`` var is unset; a set
    # ``CELERY_*`` value always wins. With the default set and
    # ``CELERY_BROKER_URL`` unset the broker resolves to Redis rather than the
    # AMQP class default — Redis is a first-class Celery broker; an operator on
    # AMQP sets ``CELERY_BROKER_URL`` explicitly.
    tai_default_fields: ClassVar[Mapping[str, str]] = {
        "broker_url": "redis_url",
        "result_backend": "redis_url",
    }

    # A running worker or beat keeps the addresses its app was built on at boot.
    broker_url: str = Field(
        default="amqp://localhost:5672//",
        description=(
            "URL of the Celery broker. Unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set the AMQP "
            "default applies."
        ),
        json_schema_extra={"reload": "recycle"},
    )
    result_backend: str = Field(
        default="redis://localhost:6379/0",
        description=(
            "URL of the Celery result backend. Unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set the "
            "default applies."
        ),
        json_schema_extra={"reload": "recycle"},
    )
    # The connection behaviour of a Redis broker / result backend URL.
    broker_redis: CeleryBrokerRedisOptions = Field(default_factory=CeleryBrokerRedisOptions)
    result_backend_redis: CeleryResultBackendRedisOptions = Field(default_factory=CeleryResultBackendRedisOptions)
    # The RedBeat store's Redis connection (a field, not a base).
    redbeat: CeleryRedbeatRedisSettings = Field(default_factory=CeleryRedbeatRedisSettings)
    # A running worker or beat keeps the prefix and the queue its app was built with at boot.
    redbeat_key_prefix: str = Field(
        default="redbeat:",
        description=(
            "Prefix of every Redis key the Celery schedule store (RedBeat) writes, the beat's lock among them. "
            "Deployments sharing one Redis set distinct values, none the beginning of another's, as well as distinct "
            "CELERY_QUEUE_NAME values."
        ),
        json_schema_extra={"reload": "recycle"},
    )
    beat_max_loop_interval: int = Field(
        default=60, description="Longest the Celery beat scheduler sleeps between checks for due schedules, in seconds."
    )
    queue_name: str = Field(
        default="celery",
        description=(
            "Celery queue the host sends tasks to, schedules fire on and a worker started without a label consumes; a "
            "labelled queue is <queue_name>.<label>. Deployments sharing one broker set distinct values, none "
            "another's value followed by .<label>; those sharing one Redis for their schedules set distinct "
            "CELERY_REDBEAT_KEY_PREFIX values as well."
        ),
        json_schema_extra={"reload": "recycle"},
    )

    worker_concurrency: int = Field(
        default=1,
        description=(
            "Worker processes in each Celery worker's pool. A live change of the tools or the settings replaces every "
            "idle process at once and a busy one after its job."
        ),
    )

    @property
    def redbeat_schedule_key(self) -> str:
        """The RedBeat schedule zset key (``redbeat::schedule`` by default)."""
        return f"{self.redbeat_key_prefix}:schedule"

    @property
    def redbeat_statics_key(self) -> str:
        """The key of RedBeat's set of ``beat_schedule`` entry names (``redbeat::statics`` by default)."""
        return f"{self.redbeat_key_prefix}:statics"

    def redbeat_task_key(self, name: str) -> str:
        """The RedBeat entry hash key for ``name``."""
        return f"{self.redbeat_key_prefix}{name}"


@settings_cache
def celery_settings() -> CelerySettings:
    """The cached :class:`CelerySettings` for this process."""
    return CelerySettings()
