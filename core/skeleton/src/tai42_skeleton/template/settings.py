"""Cache settings for :class:`ResourceManager`, co-located with the impl.

Composes the kit settings machinery (:class:`tai42_kit.settings.TaiBaseSettings`
plus the ``settings_cache`` reset registry).
"""

from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class FileLoadingSettings(TaiBaseSettings):
    """Config for the document loaders behind :meth:`ResourceManager.load_file`."""

    model_config = SettingsConfigDict(env_prefix="FILE_LOADING_", frozen=True)

    max_bytes: int = Field(
        default=25 * 1024 * 1024,
        gt=0,
        description="Largest document in bytes a file loader reads; a larger one is refused.",
    )


class TemplateCacheSettings(TaiBaseSettings):
    """Config for the rendered-template cache: its TTL and max size."""

    model_config = SettingsConfigDict(
        env_prefix="TEMPLATE_CACHE_",
    )

    ttl: int | None = Field(
        default=60 * 5,
        description=(
            "Seconds a compiled template is cached, and how long a template edited directly in storage may stay stale; "
            "none, null or undefined caches with no expiry, and 0 stops caching stored templates."
        ),
    )
    max_size: int | None = Field(
        default=1024,
        description=(
            "Most compiled templates each worker caches; set it at or above the number of templates the deployment "
            "renders. none, null or undefined sets no limit, and 0 turns the cache off."
        ),
    )

    @field_validator("ttl", "max_size", mode="before")
    @classmethod
    def parse_empty_or_none(cls, v: Any) -> Any:
        """Read an empty or ``none``/``null``/``undefined`` string as ``None`` (no expiry, no size limit)."""
        if v == "":
            return None

        if isinstance(v, str) and v.lower() in ("none", "null", "undefined"):
            return None

        return v


@settings_cache
def template_cache_settings() -> TemplateCacheSettings:
    """The cached :class:`TemplateCacheSettings` for this process."""
    return TemplateCacheSettings()


@settings_cache
def file_loading_settings() -> FileLoadingSettings:
    """The cached :class:`FileLoadingSettings` for this process."""
    return FileLoadingSettings()
