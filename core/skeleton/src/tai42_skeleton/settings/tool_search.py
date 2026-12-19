"""``TAI_TOOLS_*`` config of the tool search a model finds the tools of its reach with."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class ToolSearchSettings(TaiBaseSettings):
    """The bound of a tool search, a session's and a model call's alike."""

    model_config = SettingsConfigDict(env_prefix="TAI_TOOLS_")

    search_max_results: int = Field(
        default=10,
        gt=0,
        description=(
            "The tools a tool search answers when it names no number, in a session and in a model call; in a model "
            "call also the most it may ask for."
        ),
    )


@settings_cache
def tool_search_settings() -> ToolSearchSettings:
    """The cached tool-search settings, re-read on a settings reload."""
    return ToolSearchSettings()
