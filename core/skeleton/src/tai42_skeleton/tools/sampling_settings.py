"""``TAI_SAMPLING_*`` config for the platform-LLM sampling fallback budgets.

Co-located with the sampling bridge: a per-call token ceiling (the default
applied when a caller passes no ``max_tokens``; an over-ask is refused loudly,
never silently clamped) and a per-invocation ceiling on how many ``ctx.sample()``
calls one in-process tool invocation may make through the bridge. Read at call
time through the ``settings_cache`` accessor.
"""

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class SamplingSettings(TaiBaseSettings):
    """``TAI_SAMPLING_*`` sampling-fallback budget settings."""

    model_config = SettingsConfigDict(env_prefix="TAI_SAMPLING_")

    max_tokens_per_call: int = Field(
        default=32768,
        gt=0,
        description=(
            "Most tokens one sampling request through the platform's model may ask for, and the limit when it asks for "
            "none; a larger request is refused."
        ),
    )

    max_calls_per_invocation: int = Field(
        default=20,
        gt=0,
        description=(
            "Most sampling requests one tool call may make through the platform's model before further ones are "
            "refused."
        ),
    )


@settings_cache
def sampling_settings() -> SamplingSettings:
    """Return the cached ``TAI_SAMPLING_*`` settings singleton."""
    return SamplingSettings()
