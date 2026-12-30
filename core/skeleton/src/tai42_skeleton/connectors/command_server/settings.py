"""The command server's setting: the image its sandbox sessions run."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class CommandServerSettings(TaiBaseSettings):
    """The command image, named by digest so every session made under one value runs the same image."""

    model_config = SettingsConfigDict(env_prefix="CONNECTORS_")

    command_image: str | None = Field(
        default=None,
        pattern=r"^[^\s@]+@sha256:[0-9a-f]{64}$",
        description=(
            "Image that members' MCP servers run in, named by digest (<name>@sha256:<64 hex>); its user's home is "
            "/home/sandbox. Unset, a sandbox provider that isolates offers no command server; a provider that does "
            "not isolate runs the servers on the host and needs no image."
        ),
    )


@settings_cache
def command_server_settings() -> CommandServerSettings:
    """Return the cached command-server settings."""
    return CommandServerSettings()
