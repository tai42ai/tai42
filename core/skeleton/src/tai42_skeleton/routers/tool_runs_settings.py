"""``TAI_TOOL_RUNS_*`` config for the background tool-run surface.

Settings are co-located with the router and de-mixed like the interactions
config: the Redis connection is a field composed from the kit connection shape
(not a base the feature config extends), so the feature settings declare only
feature fields. Connection values read from the ``TAI_TOOL_RUNS_REDIS_*`` env;
feature values from ``TAI_TOOL_RUNS_*``.
"""

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.access_control.identity import ReadinessTarget
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import TaiBaseSettings, settings_cache


class ToolRunsRedisSettings(RedisConnectionSettings):
    """Per-deploy Redis holding the run records, per-run liveness keys, and the recent-runs index.

    Connection values come from the ``TAI_TOOL_RUNS_REDIS_*`` env (``TAI_TOOL_RUNS_REDIS_URL``
    ...), or the shared ``TAI_DEFAULT_REDIS_URL``; absent = the tool-run store is unconfigured
    and the feature answers OFF.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_TOOL_RUNS_")

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the tool-run store; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set "
            "background tool runs are switched off."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the tool-run store Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when unset."
        ),
    )

    socket_connect_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds a connect to the tool-run store Redis may take before the operation fails.",
    )
    socket_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds one tool-run store Redis command may wait for its reply before the operation fails.",
    )


class ToolRunsSettings(TaiBaseSettings):
    """``TAI_TOOL_RUNS_*`` feature settings for the background tool-run surface."""

    model_config = SettingsConfigDict(env_prefix="TAI_TOOL_RUNS_")

    # Infra: the redis connection is composed from the kit (a field, not a base),
    # so the feature config declares no connection fields of its own.
    redis: ToolRunsRedisSettings = Field(default_factory=ToolRunsRedisSettings)

    key_prefix: str = Field(default="tool_runs:", description="Prefix of every Redis key the tool-run store writes.")

    recent_runs_limit: int = Field(default=50, gt=0, description="Most recent runs kept in each tool's run list.")

    result_ttl_seconds: int = Field(
        default=86400,
        gt=0,
        description=(
            "Seconds a background run's record, with its result or error, is kept after the run ends; "
            "while the run goes it is always kept."
        ),
    )

    liveness_ttl_seconds: int = Field(
        default=30,
        gt=0,
        description=(
            "Seconds a running tool run counts as alive without a heartbeat; a run silent longer is marked lost."
        ),
    )

    max_concurrent_runs: int = Field(
        default=32,
        gt=0,
        description=(
            "Most background tool runs one server worker process runs at once; past it a new run is refused with 503."
        ),
    )

    # The platform's declared drain budget, with three uses. How long the shutdown
    # handler waits for cancelled supervisors to write their terminal records before
    # teardown proceeds to close pooled clients (a run that does not finish its
    # terminal write in this window reconciles to ``lost`` later); this wait is
    # part of the drain a leaving worker announces to a fleet restart. The per-step drain
    # budget of a config reload's retire of the previous serving generation, as
    # ``epoch_retire`` sets out. The recycle orchestrator's per-step budget. The fleet
    # apply window (``TAI_BUS_APPLY_TIMEOUT``) stays at or above three of it — the boot
    # rules refuse a config where it does not. Must be positive.
    shutdown_drain_seconds: float = Field(
        default=10,
        gt=0,
        description=(
            "The platform's drain budget in seconds: how long shutdown and a settings reload wait for work in flight "
            "to finish. The fleet apply window must stay at least three times this."
        ),
    )


@settings_cache
def tool_runs_settings() -> ToolRunsSettings:
    """Return the cached ``TAI_TOOL_RUNS_*`` settings singleton."""
    return ToolRunsSettings()


def tool_runs_store_configured() -> bool:
    """Whether this deployment configures the tool-run Redis store at all.

    Resolved through the SAME pydantic-settings the store connects with (its own
    ``TAI_TOOL_RUNS_REDIS_*`` env or the shared ``TAI_DEFAULT_REDIS_URL``), read
    fresh — not the cached singleton — so a config reload re-evaluates. A set
    ``redis_url`` is the signal the store is wired up; without one, the tool-run
    surface answers OFF rather than reaching for an absent Redis.
    """
    return bool(ToolRunsRedisSettings().redis_url)


def readiness_targets() -> list[ReadinessTarget]:
    """The tool-runs Redis, when one is configured."""
    redis = tool_runs_settings().redis
    return [ReadinessTarget("tool_runs", RedisClient, redis)] if redis.redis_url else []
