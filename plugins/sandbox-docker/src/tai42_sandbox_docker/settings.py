"""Settings for the Docker sandbox provider (the ``SANDBOX_DOCKER_`` env group).

:class:`DockerSandboxSettings` mixes in
:class:`~tai42_kit.sandbox.SandboxDispatchSettings`, the reap interval and the
default per-``exec`` timeout this provider dispatches (read through
:meth:`DockerSandbox.dispatch_settings`): those names, defaults and reload classes
are declared once there, under this group's own prefix. The group claims its prefix
(``env_prefix_owned``): an unknown ``SANDBOX_DOCKER_*`` name is refused at boot.

``host`` is REQUIRED and has no default — a mis-wired deployment must fail loudly
at first use rather than silently target a local socket. The mTLS client identity
that speaks the engine control API is read from files, by default under the
canonical ``/certs/client`` mount: only the three file PATHS are settings, so the
certificate and key material never enter the app env — the one channel a client
identity must never leak through. Every knob (``host``, the cert paths, the
readiness-probe switches, the resource-cap fallbacks, the pull policy) is ordinary
env. Every spec credential rides ``spec.env`` as a ``SecretStr`` and is unwrapped
ONLY at the engine call, never here.
"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.sandbox import SandboxDispatchSettings
from tai42_kit.settings import settings_cache


class DockerSandboxSettings(SandboxDispatchSettings):
    """The ``SANDBOX_DOCKER_`` env group backing the Docker sandbox provider."""

    model_config = SettingsConfigDict(
        env_prefix="SANDBOX_DOCKER_",
    )
    env_prefix_owned: ClassVar[bool] = True

    # Required with no default, so a mis-wired deployment fails at first use instead of
    # targeting a local socket.
    host: str = Field(description="Docker engine endpoint: a unix:///... socket path or tcp://host:port. Required.")

    tls_verify: bool = Field(
        default=True,
        description=(
            "Whether a tcp:// engine is reached over mutual TLS with the certificates below. An unauthenticated tcp:// "
            "engine is not supported."
        ),
    )
    tls_cert_path: str = Field(
        default="/certs/client/cert.pem",
        description="Path of the client certificate used for mutual TLS with a tcp:// engine.",
    )
    tls_key_path: str = Field(
        default="/certs/client/key.pem", description="Path of the client key used for mutual TLS with a tcp:// engine."
    )
    tls_ca_path: str = Field(
        default="/certs/client/ca.pem",
        description="Path of the CA certificate the engine's certificate is checked against.",
    )

    default_cpu: float | None = Field(
        default=None,
        description=(
            "CPU limit, in cores, of a session whose request sets none; unset leaves such a session without one."
        ),
    )
    default_memory_mb: int | None = Field(
        default=None,
        description=(
            "Memory limit, in megabytes, of a session whose request sets none; unset leaves such a session without one."
        ),
    )

    pull_policy: Literal["missing", "never"] = Field(
        default="missing",
        description=(
            "When images are pulled: missing pulls an image only when the engine lacks it; never refuses a missing "
            "image, for an engine with no registry access."
        ),
    )

    readiness_probe_enabled: bool = Field(
        default=False,
        description=(
            "Whether creating a session first proves, with a probe container, that the engine's egress firewall blocks "
            "the engine's control address while DNS stays reachable; a failed probe refuses the session."
        ),
    )

    readiness_probe_image: str = Field(
        default="busybox:latest",
        description="Image of the probe container; a small image carrying nc. Pulled under pull_policy.",
    )

    readiness_probe_timeout_seconds: float = Field(
        default=30.0,
        description="Longest the whole readiness probe may take, in seconds; past it the session is refused.",
    )


@settings_cache
def docker_sandbox_settings() -> DockerSandboxSettings:
    """The process-cached :class:`DockerSandboxSettings`."""
    return DockerSandboxSettings()  # pyright: ignore[reportCallIssue]
