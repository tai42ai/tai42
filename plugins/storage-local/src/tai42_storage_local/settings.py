"""Environment-configured settings for the local-filesystem storage backend."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class LocalStorageSettings(TaiBaseSettings):
    """``STORAGE_LOCAL_*`` settings for the local-filesystem storage backend."""

    model_config = SettingsConfigDict(
        env_prefix="STORAGE_LOCAL_",
    )

    root_path: str | None = Field(
        default=None,
        description=(
            "Directory files are stored under; unset or empty leaves local storage unconfigured, and every storage "
            "call fails."
        ),
    )
    create_dirs: bool = Field(
        default=True,
        description=(
            "Whether missing parent directories are created when a file is written and removed when a delete "
            "empties them. Off, the store makes and removes no directory a key needs: the operator makes every "
            "such directory; the store's own directory of partial uploads stays its own."
        ),
    )


@settings_cache
def storage_settings() -> LocalStorageSettings:
    """The cached local-storage settings, re-read on a settings reload."""
    return LocalStorageSettings()
