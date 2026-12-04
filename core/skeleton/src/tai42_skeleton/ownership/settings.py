"""``TAI_OWNERSHIP_VIEW_*``: the administrator's existence view of the team things."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class OwnershipViewSettings(TaiBaseSettings):
    """``TAI_OWNERSHIP_VIEW_*``: the rows one page of the existence view answers."""

    model_config = SettingsConfigDict(env_prefix="TAI_OWNERSHIP_VIEW_")

    page_size: int = Field(default=100, gt=0)


@settings_cache
def ownership_view_settings() -> OwnershipViewSettings:
    """Return the process-cached :class:`OwnershipViewSettings`."""
    return OwnershipViewSettings()
