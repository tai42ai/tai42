"""``TAI_AGENTS_*`` limits shared by the agents in this package.

The concrete ``TaiBaseSettings`` subclass self-registers with the settings
registry, so a live-reload reset re-reads the env with no extra wiring. Every
field carries a positive safe default — never hardcoded at a use site, never
unlimited.
"""

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class AgentsParkRedisSettings(RedisConnectionSettings):
    """The agents plugin's OWN durable Redis, holding the async-park index.

    The index reverses a parked interaction id back to its parked agent run.

    Independent of the checkpoint provider (a park checkpointed to postgres still
    needs a durable, cross-worker index to find it), and independent of the
    interactions store. Connection values read from ``TAI_AGENTS_REDIS_*``
    (``TAI_AGENTS_REDIS_URL`` ...), or the shared ``TAI_DEFAULT_REDIS_URL``; absent
    means no durable park index, so a park-capable run is refused loudly rather than
    parked into a store that cannot record it.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_AGENTS_")

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the agents park index; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set "
            "parked agent runs cannot be indexed, so a run that would park is refused."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the agents park index Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when "
            "unset."
        ),
    )


@settings_cache
def agents_park_redis_settings() -> AgentsParkRedisSettings:
    """The cached park-index Redis settings, re-read on a settings reload."""
    return AgentsParkRedisSettings()


class AgentsLimitsSettings(TaiBaseSettings):
    """``TAI_AGENTS_*`` limits shared by the agents in this package."""

    model_config = SettingsConfigDict(env_prefix="TAI_AGENTS_")

    max_voters: int = Field(
        default=16,
        gt=0,
        description="Most voters one voting call may ask; a call with more is refused before any voter runs.",
    )

    voter_concurrency: int = Field(
        default=8, gt=0, description="Most voters of one voting call that run at once; the rest wait their turn."
    )

    embedding_dims_cache_size: int = Field(
        default=64,
        gt=0,
        description=(
            "Most embedding models whose vector size the retrieval agent remembers; the oldest is forgotten past it."
        ),
    )

    system_prompt_cache_default: bool = Field(
        default=True,
        description=(
            "Whether an agent's system prompt is marked for the model provider's prompt cache, so a provider that "
            "supports it caches it across turns. A run's own system_content_kwargs overrides it."
        ),
    )

    chained_park_horizon_cap_hours: int = Field(
        default=24 * 7,
        gt=0,
        description=(
            "Longest an agent run waiting on a nested run's answer stays parked, in hours; the nearer of this, the "
            "nested ask's deadline and the run's retention applies."
        ),
    )

    default_recursion_limit: int = Field(
        default=50,
        gt=0,
        description=(
            "Most graph steps one agent turn may take when the run sets no recursion_limit; a tool-calling cycle is "
            "two steps. Bounds paid model calls in a runaway loop."
        ),
    )

    structured_output_reprompt_cap: int = Field(
        default=3,
        gt=0,
        description=(
            "Times per run an agent asks the model again when its final answer does not match the requested "
            "response_format; past it the run ends with an error naming the schema."
        ),
    )

    graph_cache_size: int = Field(
        default=64,
        gt=0,
        description="Most compiled agent graphs each event loop keeps for reuse; the oldest is dropped past it.",
    )


@settings_cache
def agents_limits_settings() -> AgentsLimitsSettings:
    """The cached agents-limits settings, re-read on a settings reload."""
    return AgentsLimitsSettings()
