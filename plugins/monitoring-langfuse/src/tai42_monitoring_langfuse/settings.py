"""Langfuse connection settings: the ``LANGFUSE_`` env group.

``to_project_config`` maps the env group onto the plugin's own
:class:`~tai42_monitoring_langfuse.project.LangfuseProject`.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_monitoring_langfuse.project import LangfuseProject


class LangfuseSettings(TaiBaseSettings):
    """Reads ``LANGFUSE_PUBLIC_KEY`` / ``LANGFUSE_SECRET_KEY`` / ``LANGFUSE_HOST``.

    ``tracing_environment`` becomes ``LangfuseProject.source``: writes are stamped
    with it and reads scoped to it, so callers sharing one project see only their
    own data.
    """

    model_config = SettingsConfigDict(env_prefix="LANGFUSE_")
    # The prefix is owned: a ``LANGFUSE_*`` env name that is not one of these five fields
    # (a Langfuse SDK export or debug setting, a typo) refuses boot and every env write.
    env_prefix_owned: ClassVar[bool] = True

    public_key: str = Field(
        default="",
        description=(
            "Langfuse project public key. Required with secret_key and host when Langfuse monitoring is selected."
        ),
    )
    secret_key: SecretStr | None = Field(
        default=None,
        description=(
            "Langfuse project secret key. Required with public_key and host when Langfuse monitoring is selected."
        ),
    )
    host: str = Field(
        default="",
        description="Base URL of the Langfuse server. Required with the keys when Langfuse monitoring is selected.",
    )
    timeout_seconds: int = Field(default=30, description="Longest one call to Langfuse may take, in seconds.")
    tracing_environment: str = Field(
        default="tai",
        description=(
            "Name every trace this deployment writes is stamped with; reads see only traces with this name, so "
            "deployments sharing one project stay apart."
        ),
    )

    def to_project_config(self) -> LangfuseProject:
        """The env group as the plugin's ``LangfuseProject``; raises if incomplete."""
        secret = self.secret_key.get_secret_value() if self.secret_key else ""
        if not (self.public_key and secret and self.host):
            raise ValueError(
                "Langfuse is selected but LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_HOST are not all set."
            )
        return LangfuseProject(
            public_key=self.public_key,
            secret_key=secret,
            host=self.host,
            timeout_seconds=self.timeout_seconds,
            source=self.tracing_environment,
        )


@settings_cache
def langfuse_settings() -> LangfuseSettings:
    """The cached Langfuse monitoring settings."""
    return LangfuseSettings()
