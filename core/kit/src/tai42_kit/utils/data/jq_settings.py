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
    compiled_cache_source_bytes: int = Field(
        default=8 * 1024 * 1024,
        ge=1,
        description=(
            "The most bytes of jq program source (UTF-8) one compute worker process holds compiled, a program's text "
            "with the library and prelude defs it calls, the least recently used program dropped first; the calling "
            "process holds at most as many bytes of composed program text and split preludes, and a jq library "
            "provider as many bytes of library source, or its newest library alone where that library is larger. A "
            "program larger than the bound is refused. A worker reads it from the environment it was started with, "
            "so a change converges through a process recycle."
        ),
        json_schema_extra={"reload": "recycle"},
    )


@settings_cache
def jq_settings() -> JqSettings:
    """Return the process-wide :class:`JqSettings`, cached after first load."""
    return JqSettings()
