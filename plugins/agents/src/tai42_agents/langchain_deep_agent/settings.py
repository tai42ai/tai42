"""Operator settings for the durable ``langchain_deep_agent`` session model.

The ``StateBackend``→``SandboxSessionBackend`` swap gives the deep agent a live
sandbox session per threaded run, so it needs its own operator group: the session image,
the connection-reference SERVICE creds injected into that session's shell, the network
posture, the resource caps, and the crash-resume declaration.

The ``env_prefix="TAI_AGENTS_LANGCHAIN_DEEP_"`` gives one
coherent ``TAI_AGENTS_`` family, a distinct group per agent so a deep-agent image is never
named under another agent's prefix.

The MODEL credential is deliberately ABSENT: the deep agent's LLM call runs SERVER-side via
``get_llm_async`` (already metered by the monitoring path), so ONLY service creds enter its
sandbox — the sole cred asymmetry with a coding agent whose model call runs in-session.
"""

from __future__ import annotations

import re
from typing import ClassVar

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict
from tai42_contract.sandbox import SandboxNetwork
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_agents._internal.session_cred import ConnectionCred, SessionCredSpec, StaticCred

# Re-exported so importers of the deep-agent settings surface see the canonical shared cred
# model (defined once in ``_internal.session_cred``, parsed identically by both agents).
__all__ = [
    "ConnectionCred",
    "LangchainDeepAgentSettings",
    "SessionCredSpec",
    "StaticCred",
    "langchain_deep_agent_crash_resume",
    "langchain_deep_agent_settings",
]

# A digest reference pins the exact image bytes: ``<name>@sha256:<64 hex>``. A bare tag is
# mutable, so it is rejected loudly at run start — the published lean exec image is signed
# and referenced by digest.
_DIGEST_REFERENCE_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


class LangchainDeepAgentSettings(TaiBaseSettings):
    """The durable-session operator group for ``langchain_deep_agent``.

    Self-registers with the settings registry (like ``AgentsLimitsSettings``), so a
    live-reload reset re-reads the env with no extra wiring.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_AGENTS_LANGCHAIN_DEEP_")

    session_image: str = Field(
        default="",
        description=(
            "Container image the deep agent's scratch sessions run, pinned by digest (image@sha256:...); needs only "
            "python3 and coreutils. Required: empty or a bare tag is refused when a run starts."
        ),
    )

    creds: list[SessionCredSpec] = Field(
        default_factory=list,
        description=(
            "Credentials put into each session as environment variables or bearer files: fixed values, or a caller's "
            "connection resolved per run. Never a model credential. JSON list."
        ),
    )

    session_ttl_seconds: int = Field(
        default=86400,
        gt=0,
        description=(
            "Seconds an idle session and its workspace are kept before they are removed; also bounds how long a run "
            "may stay parked."
        ),
    )

    network: SandboxNetwork | None = Field(
        default=None,
        description=(
            "Network access of the sessions: none, internal or egress. Unset uses the platform setting; a value may "
            "only be stricter than it."
        ),
    )

    cpu: float | None = Field(
        default=None,
        gt=0,
        description=(
            "CPU limit of each session, in cores; unset sets none. A sandbox that cannot enforce it refuses the "
            "session."
        ),
    )
    memory_mb: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Memory limit of each session, in megabytes; unset sets none. A sandbox that cannot enforce it refuses the "
            "session."
        ),
    )

    crash_resume: bool = Field(
        default=False,
        json_schema_extra={"reload": "recycle"},
        description="Whether a run cut off by a worker restart is started again from the beginning.",
    )

    @model_validator(mode="after")
    def _check_digest_reference(self) -> LangchainDeepAgentSettings:
        if not _DIGEST_REFERENCE_RE.match(self.session_image):
            raise ValueError(
                f"session_image must be a digest reference '<name>@sha256:<64 hex>', not a mutable tag: "
                f"{self.session_image!r}"
            )
        return self


class _CrashResumeMeta(TaiBaseSettings):
    """A lightweight read of ONLY ``TAI_AGENTS_LANGCHAIN_DEEP_CRASH_RESUME`` for the registration meta.

    Requires NONE of the full model's creds/digest image.

    Importing ``langchain_deep_agent.agent`` must NOT trigger the full
    :class:`LangchainDeepAgentSettings` validation: the digest-pinned ``session_image`` config
    error is declared to fire at RUN START, before any sandbox session is acquired — never at
    plugin import (so a marketplace/plugin-spec or import-graph read that merely imports the module
    never needs the operator env). Reading the full settings here would REGRESS a
    zero-config agent to raising on bare import. The ``crash_resume`` registration meta is
    recycle-class and read ONCE at registration, so it is sourced HERE from a model that shares the
    ``TAI_AGENTS_LANGCHAIN_DEEP_`` prefix (``TAI_AGENTS_LANGCHAIN_DEEP_CRASH_RESUME`` still controls
    it) but declares only this one defaulted field. ``registry_exclude`` keeps this internal reader
    out of the settings registry — the canonical :class:`LangchainDeepAgentSettings` remains the
    declared group that owns ``crash_resume`` and its recycle disposition.
    """

    registry_exclude: ClassVar[bool] = True

    model_config = SettingsConfigDict(env_prefix="TAI_AGENTS_LANGCHAIN_DEEP_")

    crash_resume: bool = Field(default=False, json_schema_extra={"reload": "recycle"})


def langchain_deep_agent_crash_resume() -> bool:
    """Read the ``crash_resume`` recycle-class setting for the registration meta, without full validation.

    Skips the full :class:`LangchainDeepAgentSettings` validation — importing the agent
    module must not require the digest-pinned ``session_image`` or any other operator env.
    """
    return _CrashResumeMeta().crash_resume


@settings_cache
def langchain_deep_agent_settings() -> LangchainDeepAgentSettings:
    """The cached :class:`LangchainDeepAgentSettings` for this process."""
    return LangchainDeepAgentSettings()
