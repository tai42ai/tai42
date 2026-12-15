"""Environment-configured settings for the local-filesystem storage backend."""

from __future__ import annotations

from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class LocalStorageSettings(TaiBaseSettings):
    """``STORAGE_LOCAL_*`` settings for the local-filesystem storage backend."""

    model_config = SettingsConfigDict(
        env_prefix="STORAGE_LOCAL_",
    )

    # The storage root; unset (or empty) leaves the backend unconfigured and every call refuses.
    root_path: str | None = None
    # On, the store makes missing parent directories on write and removes the ones a delete empties.
    # Off, the store makes and removes no directory a key needs: every such directory is the
    # operator's to make; the store's own directory of partial uploads stays its own.
    create_dirs: bool = True


@settings_cache
def storage_settings() -> LocalStorageSettings:
    """The cached local-storage settings, re-read on a settings reload."""
    return LocalStorageSettings()
