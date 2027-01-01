"""The deployment's publishing settings: the publish domain and the wait for an app's start."""

from __future__ import annotations

from typing import ClassVar, Final

from pydantic import Field, field_validator
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_skeleton.publications.host_names import is_host_name

PUBLICATIONS_DOMAIN_SETTING: Final = "TAI_PUBLICATIONS_DOMAIN"


class PublicationsSettings(TaiBaseSettings):
    """``TAI_PUBLICATIONS_*`` settings: where publications stand and how long an app may take to start."""

    model_config = SettingsConfigDict(env_prefix="TAI_PUBLICATIONS_")
    env_prefix_owned: ClassVar[bool] = True

    domain: str | None = Field(
        default=None,
        description=(
            "The publish domain, a bare host name with no scheme, port or path: every publication stands at its name "
            "under it. Unset, it is the host of TAI_PUBLIC_BASE_URL."
        ),
    )
    start_timeout_seconds: int = Field(
        default=60,
        gt=0,
        description=(
            "How long, in seconds, a request waits for a published app's start to listen on its port, and the age "
            "past which the start of a worker that died is taken over."
        ),
    )

    @field_validator("domain")
    @classmethod
    def _lower_case_host_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_host_name(value):
            raise ValueError(
                f"{PUBLICATIONS_DOMAIN_SETTING} {value!r} is refused: it must be a bare host name, with no scheme, "
                "port or path, and no IP address"
            )
        return value.lower()


@settings_cache
def publications_settings() -> PublicationsSettings:
    """The cached :class:`PublicationsSettings`, re-read on a settings reload."""
    return PublicationsSettings()


__all__ = ["PUBLICATIONS_DOMAIN_SETTING", "PublicationsSettings", "publications_settings"]
