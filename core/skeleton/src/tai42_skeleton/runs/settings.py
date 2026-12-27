"""``TAI_RUNS_INDEX_*`` and ``TAI_RUNS_EXPORT_*`` config for the runs index.

The store itself binds the shared skeleton Postgres component (no connection fields
of its own — it rides ``component_store_settings(SKELETON_COMPONENT)`` like the
versioned-document store), so this config carries only the feature knobs: the opt-in
retention window the prune consumes, the list page-size cap and the export's row bound.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class RunIndexSettings(TaiBaseSettings):
    """``TAI_RUNS_INDEX_*`` feature knobs: the retention window and the list page-size cap."""

    model_config = SettingsConfigDict(env_prefix="TAI_RUNS_INDEX_")

    retention_days: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Age in days past which the clean-up (tai runs prune) deletes a run; the setting alone deletes nothing. "
            "The clean-up keeps every run of a session that still exists; unset, it deletes none."
        ),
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


class RunsExportSettings(TaiBaseSettings):
    """``TAI_RUNS_EXPORT_*``: the most rows one export of the runs index answers."""

    model_config = SettingsConfigDict(env_prefix="TAI_RUNS_EXPORT_")

    max_rows: int = Field(
        default=10000,
        gt=0,
        description="Most runs one export of the run list returns; an export matching more is refused, never cut.",
    )


@settings_cache
def runs_export_settings() -> RunsExportSettings:
    """Return the process-cached :class:`RunsExportSettings`."""
    return RunsExportSettings()
