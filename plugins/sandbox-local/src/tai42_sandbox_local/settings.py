"""Settings for the direct/host sandbox provider (the ``SANDBOX_LOCAL_`` group).

``SandboxLocalSettings`` reads the ``SANDBOX_LOCAL_`` env group and mixes in
:class:`~tai42_kit.sandbox.SandboxDispatchSettings`, the lifecycle surface the
provider dispatches (``reap_interval_seconds`` / ``exec_default_timeout_seconds``,
read through :meth:`LocalSandbox.dispatch_settings`): the names, defaults and reload
classes are declared once there, under this group's own prefix. The group claims its
prefix (``env_prefix_owned``): an unknown ``SANDBOX_LOCAL_*`` name is refused at boot.

Two provider-specific fields:

- ``root`` — the host workspace ROOT. A ``persistent`` session's workspace is the
  NAMED directory ``<root>/<workspace_key>``; changing it strands the existing
  durable workspaces, so it is RECYCLE-class (it binds provisioned on-disk state).
- ``base_path`` — the ``PATH`` seeded into the CLEAN subprocess env so a host
  subprocess can resolve its binary WITHOUT inheriting the host ``os.environ``. A
  ``spec.env`` / per-exec ``env`` ``PATH`` overrides it. It binds no provisioned
  state, so it is HOT.

There is NO resource-cap or isolation knob here: the direct host mode has no
cap/isolation machinery, so a spec asking for one is REJECTED loudly by the
provider, never silently run uncapped/unisolated.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.sandbox import SandboxDispatchSettings
from tai42_kit.settings import settings_cache


class SandboxLocalSettings(SandboxDispatchSettings):
    """The ``SANDBOX_LOCAL_`` env group backing the direct/host sandbox provider."""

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
