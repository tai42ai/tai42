"""The sandbox settings: the dispatch surface every provider group declares, and the ``TAI_SANDBOX_`` group."""

from __future__ import annotations

import ipaddress
import re
from typing import Annotated, ClassVar

from pydantic import Field, field_validator
from pydantic_settings import NoDecode, SettingsConfigDict

from tai42_kit.clients.settings import RedisConnectionSettingsBase
from tai42_kit.settings import TaiBaseSettings, settings_cache


class SandboxDispatchSettings(TaiBaseSettings):
    """The lifecycle knob a provider dispatches: the reap sweep interval.

    Mixed into a concrete provider group's own env group rather than shared as one
    group, so the NAMES, DEFAULTS and RELOAD CLASSES are declared once while each
    provider keeps its own ``env_prefix`` (``model_config`` merges down the MRO,
    so the subclass's prefix wins).
    """

    # Abstract mixin — its field names are unprefixed and it claims no env of its
    # own; excluded from the settings registry. Own-attribute flag, so the
    # concrete per-provider subclasses still register.
    registry_exclude: ClassVar[bool] = True

    reap_interval_seconds: int = Field(
        default=300, description="Seconds between sweeps that remove sandbox sessions past their idle lifetime."
    )


class SandboxSettings(RedisConnectionSettingsBase):
    """The ``TAI_SANDBOX_`` group: the ledger's Redis, the claims' timeouts, the bounds and the networks.

    The ledger's connection reads ``TAI_SANDBOX_REDIS_URL``, or the shared ``TAI_DEFAULT_REDIS_URL``.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_SANDBOX_")

    # A live change would move an act in flight off the ledger that holds its claim.
    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the sandbox ledger; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set Redis "
            "is not configured."
        ),
        json_schema_extra={"reload": "recycle"},
    )
    key_prefix: str = Field(
        default="tai42:sandbox:",
        description="The namespace of every ledger key.",
        json_schema_extra={"reload": "excluded"},
    )
    create_timeout_seconds: float = Field(
        default=300,
        gt=0,
        description=(
            "How long a create may stay silent before it counts as abandoned; one that renews its claim may run "
            "longer. The end of a create that failed is cut at it, and a session whose compute is being ended is "
            "left alone by the recovery for as long."
        ),
    )
    prepare_timeout_seconds: float = Field(
        default=1800,
        gt=0,
        description="How long a prepare's claim holds with no renewal.",
    )
    prepare_poll_seconds: float = Field(
        default=2,
        gt=0,
        description=(
            "How long a caller waits between two reads of an environment another is preparing, and the reach's "
            "apply between two reads of a session whose create is in flight."
        ),
    )
    prepared_environment_retention_seconds: float = Field(
        default=2592000,
        gt=0,
        description="How long a prepared environment no session row names is kept after its last use.",
    )
    exec_output_max_bytes: int = Field(
        default=1048576,
        gt=0,
        description=(
            "The most output one exec may produce; past it the exec ends and its result is marked truncated. "
            "An interactive exec started with no deadline is under no bound."
        ),
    )
    put_file_max_bytes: int = Field(
        default=268435456,
        gt=0,
        description="The largest file transfer into a session; a larger one is refused before it starts.",
    )
    file_transfer_timeout_seconds: float = Field(
        default=120,
        gt=0,
        description=(
            "The bound of one file transfer or directory listing, of each of the sandbox's own commands at a "
            "create, and of the silence of a provider's environment stream at a create."
        ),
    )
    egress_allow: list[str] = Field(
        default_factory=list,
        description=(
            "The host names and CIDRs an egress session may reach; empty is every public address. "
            "A provider that cannot enforce the list refuses an egress session while it is set."
        ),
    )

    images: list[Annotated[str, Field(min_length=1)]] = Field(
        default_factory=list,
        description=(
            "The images a template's environment may name in place of its kind's base image; a template naming "
            "one outside the list is refused, and an empty list refuses every one."
        ),
    )

    internal_cidrs: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="The CIDRs of the deployment's own private network, comma-separated; empty is none declared.",
    )

    @field_validator("egress_allow")
    @classmethod
    def _check_egress_allow(cls, value: list[str]) -> list[str]:
        for entry in value:
            if not _is_cidr(entry) and not _HOST_NAME_RE.fullmatch(entry):
                raise ValueError(f"egress_allow entry {entry!r} is neither a host name nor a CIDR")
        return value

    @field_validator("internal_cidrs", mode="before")
    @classmethod
    def _split_internal_cidrs(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        return [entry.strip() for entry in value.split(",")] if value.strip() else []

    @field_validator("internal_cidrs")
    @classmethod
    def _check_internal_cidrs(cls, value: list[str]) -> list[str]:
        for entry in value:
            if not _is_cidr(entry):
                raise ValueError(f"internal_cidrs entry {entry!r} is not a CIDR")
        return value


# One host name: dot-separated labels of letters, digits and inner hyphens.
_HOST_NAME_RE = re.compile(
    r"(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


def _is_cidr(entry: str) -> bool:
    try:
        ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return False
    return True


@settings_cache
def sandbox_settings() -> SandboxSettings:
    """The cached :class:`SandboxSettings` for this process."""
    return SandboxSettings()
