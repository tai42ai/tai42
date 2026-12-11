"""``TAI_RUNS_INDEX_*`` config for the runs index.

The store itself binds the shared skeleton Postgres component (no connection fields
of its own — it rides ``component_store_settings(SKELETON_COMPONENT)`` like the
versioned-document store), so this config carries only the feature knobs: the opt-in
retention window the prune consumes, and the list page-size cap.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class RunIndexSettings(TaiBaseSettings):
    """``TAI_RUNS_INDEX_*`` feature knobs: the retention window and the list page-size cap."""

    model_config = SettingsConfigDict(env_prefix="TAI_RUNS_INDEX_")

    retention_days: int | None = Field(
        default=None, ge=1, description="Days a run stays in the run list before it is deleted; unset keeps every run."
    )

    max_page_size: int = Field(
        default=200,
        gt=0,
        description="Largest page of runs the run list returns; a larger requested page is cut to this size.",
    )


@settings_cache
def run_index_settings() -> RunIndexSettings:
    """Return the process-cached :class:`RunIndexSettings`."""
    return RunIndexSettings()
