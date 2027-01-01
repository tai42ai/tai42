"""The deployment's backup settings: the largest archive of published files an import takes."""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class BackupSettings(TaiBaseSettings):
    """``TAI_BACKUP_*`` settings: the bound of an imported archive."""

    model_config = SettingsConfigDict(env_prefix="TAI_BACKUP_")
    env_prefix_owned: ClassVar[bool] = True

    max_archive_bytes: int = Field(
        default=68719476736,
        gt=0,
        description="The largest archive of published files an import takes, in bytes.",
    )


@settings_cache
def backup_settings() -> BackupSettings:
    """The cached :class:`BackupSettings`, re-read on a settings reload."""
    return BackupSettings()


__all__ = ["BackupSettings", "backup_settings"]
