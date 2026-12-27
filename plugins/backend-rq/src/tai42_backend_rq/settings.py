"""RQ backend settings.

A ``TaiBaseSettings`` subclass reading the ``RQ_`` env group, exposed through the
cached ``rq_settings`` accessor. Its Redis connection is :class:`RqRedisSettings`, the
kit's connection settings under ``RQ_``, and :func:`rq_client_kwargs` is the one set of
client kwargs every Redis connection of this backend is built from. The fields every
execution backend dispatches tools by (``manifest_key`` / ``task_timeout`` /
``tool_name_arg``) are INHERITED from ``BackendDispatchSettings`` rather than mirrored
here, under this group's own ``RQ_`` prefix; the host shares ``manifest_key`` alone.
"""

from __future__ import annotations

import os
from typing import Any, ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.backend import BackendDispatchSettings
from tai42_kit.clients import RedisConnectionSettingsBase
from tai42_kit.settings import TaiBaseSettings, settings_cache

# Holds the address a worker was given on its command line, for its whole process: the process env
# outlives a config reload's re-import of this module, and every work-horse inherits it. RQ_REDIS_URL is
# left alone: the host reads a change of it as a value this process is yet to be respawned for.
_WORKER_REDIS_URL_ENV = "TAI42_RQ_WORKER_REDIS_URL"


class RqRedisSettings(RedisConnectionSettingsBase):
    """The RQ backend's Redis connection, composed from the kit connection shape under ``RQ_``.

    ``RQ_REDIS_URL`` / ``RQ_REDIS_MAX_CONNECTIONS`` fall back to the shared
    ``TAI_DEFAULT_*`` namespace when unset; the retry and the socket timeouts
    (``RQ_RETRY_ATTEMPTS``, ``RQ_RETRY_ON_TIMEOUT``, ``RQ_SOCKET_TIMEOUT``,
    ``RQ_SOCKET_CONNECT_TIMEOUT``) are read from ``RQ_*`` alone.
    """

    model_config = SettingsConfigDict(env_prefix="RQ_")

    # A running worker keeps the connection it built at boot.
    redis_url: str | None = Field(
        default="redis://localhost:6379/0",
        description=(
            "Redis URL of the RQ task queue; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set the "
            "default applies."
        ),
        json_schema_extra={"reload": "recycle"},
    )


class RqSettings(BackendDispatchSettings, TaiBaseSettings):
    """RQ backend settings from the ``RQ_`` env group, with RQ's Redis key shapes."""

    model_config = SettingsConfigDict(env_prefix="RQ_")

    # The Redis connection every side uses, composed from the kit (a field, not a base).
    redis: RqRedisSettings = Field(default_factory=RqRedisSettings)
    # The prefix rq writes in its own code; rq takes no other.
    rq_prefix: ClassVar[str] = "rq:"
    # A running worker serves the queue it was built on.
    queue_name: str = Field(
        default="default",
        description=(
            "RQ queue the host sends tasks to, schedules run on and a worker started without a label serves; a "
            "labelled queue is <queue_name>.<label>, stored at rq:queue:<queue_name>. Each RQ deployment takes its own "
            "Redis database (RQ_REDIS_URL): its schedules, its list of workers and the beat's lock are not kept "
            "apart by the queue name."
        ),
        json_schema_extra={"reload": "recycle"},
    )

    @property
    def rq_scheduler_zset(self) -> str:
        """The zset key RQ's scheduler holds its scheduled jobs in."""
        return f"{self.rq_prefix}scheduler:scheduled_jobs"

    def rq_job_key(self, name: str) -> str:
        """The hash key for job ``name``."""
        return f"{self.rq_prefix}job:{name}"

    def rq_job_dependencies(self, name: str) -> str:
        """The dependency-set key for job ``name``."""
        return f"{self.rq_prefix}job::{name}:dependencies"

    def rq_worker_key(self, name: str) -> str:
        """The registration key for worker ``name``."""
        return f"{self.rq_prefix}worker:{name}"

    @property
    def rq_workers_key(self) -> str:
        """The set key listing every registered worker."""
        return f"{self.rq_prefix}workers"

    @property
    def rq_queues_key(self) -> str:
        """The set key listing every known queue."""
        return f"{self.rq_prefix}queues"

    def rq_queue_key(self, queue_name: str) -> str:
        """The list key for queue ``queue_name``."""
        return f"{self.rq_prefix}queue:{queue_name}"

    def rq_scheduled_registry_key(self, queue_name: str) -> str:
        """Zset of one queue's ETA/countdown jobs (RQ's scheduled-job registry)."""
        return f"{self.rq_prefix}scheduled:{queue_name}"


@settings_cache
def rq_settings() -> RqSettings:
    """The cached :class:`RqSettings`."""
    return RqSettings()


def serve_worker_redis_url(redis_url: str) -> None:
    """Make ``redis_url`` the address of every connection of this worker process, across its config reloads."""
    os.environ[_WORKER_REDIS_URL_ENV] = redis_url


def rq_client_kwargs() -> dict[str, Any]:
    """The kit Redis client kwargs for this backend's connection settings, read as bytes.

    The URL, the connection cap, the socket timeouts and the connection retry, all from
    :class:`RqRedisSettings`, but the URL of a worker given its own (:func:`serve_worker_redis_url`).
    Responses stay bytes, the shape RQ reads.
    """
    kwargs = {**rq_settings().redis.client_kwargs(), "decode_responses": False}
    worker_url = os.environ.get(_WORKER_REDIS_URL_ENV)
    if worker_url:
        kwargs["url"] = worker_url
    return kwargs
