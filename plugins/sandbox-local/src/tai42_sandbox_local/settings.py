"""Settings for the local sandbox provider (the ``SANDBOX_LOCAL_`` group).

``SandboxLocalSettings`` reads the ``SANDBOX_LOCAL_`` env group and mixes in
:class:`~tai42_kit.sandbox.SandboxDispatchSettings`, the lifecycle surface the
provider dispatches (``reap_interval_seconds`` / ``exec_default_timeout_seconds``,
read through :meth:`LocalSandbox.dispatch_settings`): the names, defaults and reload
classes are declared once there, under this group's own prefix. The group claims its
prefix (``env_prefix_owned``): an unknown ``SANDBOX_LOCAL_*`` name is refused at boot.

Two provider-specific fields:

- ``root`` — the host directory the provider keeps everything under: a key's two
  durable disks ``<root>/tai-sbx.<key>.workspace`` and ``<root>/tai-sbx.<key>.home``,
  and the compute directories. Changing it strands what stands there, so it is
  RECYCLE-class (it binds provisioned on-disk state).
- ``base_path`` — the ``PATH`` a command in a session is started with, so it resolves
  its binary WITHOUT inheriting the host ``os.environ``. A ``spec.env`` / per-exec
  ``env`` ``PATH`` overrides it. It binds no provisioned state, so it is HOT.

The network tiers' settings are the kit's (``TAI_SANDBOX_INTERNAL_CIDRS``,
``TAI_SANDBOX_EGRESS_ALLOW``). There is no resource-cap knob: a spec asking for a cap
is refused.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.sandbox import SandboxDispatchSettings
from tai42_kit.settings import settings_cache


class SandboxLocalSettings(SandboxDispatchSettings):
    """The ``SANDBOX_LOCAL_`` env group backing the local sandbox provider."""

    model_config = SettingsConfigDict(env_prefix="SANDBOX_LOCAL_")
    env_prefix_owned: ClassVar[bool] = True

    root: str = Field(
        default="/var/lib/tai-sandbox-local",
        json_schema_extra={"reload": "recycle"},
        description=(
            "Host directory every workspace is created under. Changing it leaves the existing workspaces behind."
        ),
    )

    base_path: str = Field(
        default="/usr/local/bin:/usr/bin:/bin",
        description="PATH given to commands run in a workspace; a session's or command's own PATH overrides it.",
    )


@settings_cache
def sandbox_local_settings() -> SandboxLocalSettings:
    """The cached ``SandboxLocalSettings`` for this process."""
    return SandboxLocalSettings()
