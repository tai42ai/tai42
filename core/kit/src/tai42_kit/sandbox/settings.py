"""The sandbox dispatch surface every provider group declares once."""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from tai42_kit.settings import TaiBaseSettings


class SandboxDispatchSettings(TaiBaseSettings):
    """The lifecycle knobs a provider dispatches: the reap sweep interval and the default short-exec timeout.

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
    exec_default_timeout_seconds: int = Field(
        default=300,
        description=(
            "Default longest run, in seconds, of one short command in a sandbox session when the caller sets none."
        ),
    )
