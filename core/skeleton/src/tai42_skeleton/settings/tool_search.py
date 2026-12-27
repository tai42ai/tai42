"""``TAI_TOOLS_*`` config of the tool search a session finds the tools of its reach with."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class ToolSearchSettings(TaiBaseSettings):
    """The bound of a session's tool search."""

    model_config = SettingsConfigDict(env_prefix="TAI_TOOLS_")

    search_max_results: int = Field(
        default=10,
        gt=0,
        description="The tools a session's tool search answers when it names no number.",
    )


@settings_cache
def tool_search_settings() -> ToolSearchSettings:
    """The cached tool-search settings, re-read on a settings reload."""
    return ToolSearchSettings()
