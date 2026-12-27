"""The host's backend settings — the manifest key, from ``BACKEND_*``."""

from pydantic_settings import SettingsConfigDict
from tai42_kit.backend.settings import BackendManifestSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class BackendSettings(BackendManifestSettings, TaiBaseSettings):
    """The one value of a backend's wiring the host reads, from ``BACKEND_*`` env.

    The manifest key is declared once for the host and every execution backend. The job limit and
    the tool-name argument are the backend plugin's own settings.
    """

    model_config = SettingsConfigDict(env_prefix="BACKEND_")


@settings_cache
def base_backend_settings() -> BackendSettings:
    """The process-cached :class:`BackendSettings`."""
    return BackendSettings()
