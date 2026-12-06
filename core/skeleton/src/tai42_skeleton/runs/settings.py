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

    # Opt-in retention window in DAYS. ``None`` (the default) keeps every run row
    # forever — retention is off unless a deployment sets it. The prune deletes rows
    # whose ``started_at`` is older than this; a set value must be positive.
    retention_days: int | None = Field(default=None, ge=1)

    # The list door caps a requested page size to this: it deliberately CLAMPS an
    # oversized page rather than refusing it, so a huge ``page_size`` cannot pull an
    # unbounded slice; only malformed ``< 1`` paging is rejected. Must be positive.
    max_page_size: int = Field(default=200, gt=0)


@settings_cache
def run_index_settings() -> RunIndexSettings:
    """Return the process-cached :class:`RunIndexSettings`."""
    return RunIndexSettings()


class RunsExportSettings(TaiBaseSettings):
    """``TAI_RUNS_EXPORT_*``: the most rows one export of the runs index answers."""

    model_config = SettingsConfigDict(env_prefix="TAI_RUNS_EXPORT_")

    # An export the caller's scope and filters match more rows than this is refused, never cut.
    max_rows: int = Field(default=10000, gt=0)


@settings_cache
def runs_export_settings() -> RunsExportSettings:
    """Return the process-cached :class:`RunsExportSettings`."""
    return RunsExportSettings()
