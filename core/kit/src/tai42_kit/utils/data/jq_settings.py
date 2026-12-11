"""The ``JQ_`` settings group, read on both sides of the jq seam: the caller and its compute workers."""

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from tai42_kit.settings import TaiBaseSettings, settings_cache

__all__ = ["JqSettings", "jq_settings"]


class JqSettings(TaiBaseSettings):
    """Process-wide jq settings, read from ``JQ_``-prefixed environment variables."""

    model_config = SettingsConfigDict(env_prefix="JQ_")

    timeout_seconds: float = Field(
        default=10,
        gt=0,
        description=(
            "Time budget in seconds for one jq job (a compile, an evaluation, or both), counted from the moment "
            "a compute worker takes it up; past it the worker is killed and the call fails."
        ),
    )
    compiled_cache_size: int = Field(
        default=512,
        ge=1,
        description=(
            "How many compiled jq programs each compute-pool worker process keeps, the least recently used "
            "dropped first; the calling process keeps as many program digests. A worker reads it from the "
            "environment it was started with, so a change converges through a process recycle."
        ),
        json_schema_extra={"reload": "recycle"},
    )


@settings_cache
def jq_settings() -> JqSettings:
    """Return the process-wide :class:`JqSettings`, cached after first load."""
    return JqSettings()
