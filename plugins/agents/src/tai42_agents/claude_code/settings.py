"""``TAI_AGENTS_CLAUDE_*`` operator settings for the ``claude_code`` agent.

The concrete ``TaiBaseSettings`` subclass self-registers with the settings registry (like
``AgentsLimitsSettings``), so a live-reload reset re-reads the env with no extra wiring.

Two invariants are enforced HERE, at settings-resolution time — BEFORE any sandbox session is
acquired, so a misconfiguration fails loudly at run start rather than mid-drive:

* **Exactly-one model auth** — ``api_key`` XOR ``oauth_token``. Neither or both is a loud
  config error (no silent precedence). The matching env var (``ANTHROPIC_API_KEY`` XOR
  ``CLAUDE_CODE_OAUTH_TOKEN``) is the ONLY model credential injected into the session.
* **Digest-only session image** — ``session_image`` MUST be a ``...@sha256:<64 hex>`` digest
  reference; a bare tag is rejected (the claude session image is published and pinned by digest).

``SessionCredSpec`` is the operator's session-cred entry (a discriminated union of a plain
static value and a per-caller connection reference); the agent injects ONLY this list plus the
one model credential into a CLEAN session env — never the host env.
"""

from __future__ import annotations

import re
from typing import ClassVar

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import SettingsConfigDict
from tai42_contract.sandbox import SandboxNetwork
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_agents._internal.session_cred import ConnectionCred, SessionCredSpec, StaticCred

# Re-exported so importers of the ``claude_code`` settings surface see the canonical shared
# cred model (defined once in ``_internal.session_cred``, parsed identically by both agents).
__all__ = [
    "ANTHROPIC_API_KEY_ENV",
    "CLAUDE_CODE_OAUTH_TOKEN_ENV",
    "ClaudeCodeSettings",
    "ConnectionCred",
    "SessionCredSpec",
    "StaticCred",
    "claude_code_crash_resume",
    "claude_code_settings",
]

# A digest reference pins the exact image bytes: ``<name>@sha256:<64 lowercase hex>``. A bare
# tag (mutable) is refused so a session can never silently run a re-pushed image.
_DIGEST_RE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")

# The env var each auth mode injects into the session — the SDK reads these natively.
ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
CLAUDE_CODE_OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 constant identifier, not a secret value


class ClaudeCodeSettings(TaiBaseSettings):
    """Operator settings for the ``claude_code`` agent (``TAI_AGENTS_CLAUDE_*``).

    Part of the plugin's ``TAI_AGENTS_`` family (the park Redis is ``TAI_AGENTS_REDIS_*``).
    """

    model_config = SettingsConfigDict(env_prefix="TAI_AGENTS_CLAUDE_")

    api_key: SecretStr | None = Field(
        default=None,
        description="Anthropic API key the coding agent uses (billed per use). Set this or oauth_token, not both.",
    )
    oauth_token: SecretStr | None = Field(
        default=None,
        description=(
            "Claude subscription token the coding agent uses, made with `claude setup-token`. Set this or api_key, not "
            "both."
        ),
    )

    session_image: str = Field(
        description="Container image coding sessions run, pinned by digest (image@sha256:...); a bare tag is refused."
    )

    creds: list[SessionCredSpec] = Field(
        default_factory=list,
        description=(
            "Credentials put into each coding session as environment variables or bearer files: fixed values, or a "
            "caller's connection resolved per run. JSON list."
        ),
    )

    hook_settings: dict | None = Field(
        default=None,
        description=(
            "Claude Code hooks configuration written as-is into each session's .claude/settings.json. Its shell "
            "commands run inside the session."
        ),
    )

    model: str | None = Field(
        default=None, description="Model the coding agent uses; unset uses the SDK's default. Pin it in production."
    )

    max_turns: int = Field(default=100, gt=0, description="Most model turns one coding run may take.")
    max_budget_usd: float | None = Field(
        default=None, description="Most a coding run may spend, in US dollars; unset sets no limit."
    )

    run_timeout_seconds: int = Field(
        default=3600,
        gt=0,
        description=(
            "Longest one coding run may take, in seconds; past it the run fails with a timeout. Set it at or above the "
            "platform turn budget."
        ),
    )

    session_ttl_seconds: int = Field(
        default=86400,
        gt=0,
        description="Seconds an idle coding session and its workspace are kept before they are removed.",
    )

    network: SandboxNetwork | None = Field(
        default=None,
        description=(
            "Network access of coding sessions: none, internal or egress. Unset uses the platform setting; a value may "
            "only be stricter than it."
        ),
    )

    crash_resume: bool = Field(
        default=False,
        json_schema_extra={"reload": "recycle"},
        description="Whether a coding run cut off by a worker restart is started again from the beginning.",
    )

    @model_validator(mode="after")
    def _validate_auth_and_image(self) -> ClaudeCodeSettings:
        if (self.api_key is None) == (self.oauth_token is None):
            raise ValueError(
                "claude_code requires EXACTLY ONE model credential: set TAI_AGENTS_CLAUDE_API_KEY "
                "(ANTHROPIC_API_KEY) XOR TAI_AGENTS_CLAUDE_OAUTH_TOKEN (CLAUDE_CODE_OAUTH_TOKEN), "
                "never neither and never both."
            )
        if not _DIGEST_RE.fullmatch(self.session_image):
            raise ValueError(
                "claude_code session_image must be a digest reference '<name>@sha256:<64 hex>', "
                f"not a bare tag: {self.session_image!r}"
            )
        return self

    def model_credential(self) -> tuple[str, SecretStr]:
        """The one model credential ``(env_name, secret)`` to inject.

        The exactly-one auth the after-validator already guaranteed is set.
        """
        if self.api_key is not None:
            return ANTHROPIC_API_KEY_ENV, self.api_key
        if self.oauth_token is None:
            raise AssertionError
        return CLAUDE_CODE_OAUTH_TOKEN_ENV, self.oauth_token


class _CrashResumeMeta(TaiBaseSettings):
    """A lightweight read of ONLY ``TAI_AGENTS_CLAUDE_CRASH_RESUME`` for the registration-time meta.

    Requires NONE of the full model's creds/image.

    Importing ``claude_code.agent`` must NOT trigger the full ``ClaudeCodeSettings`` validation:
    the exactly-one-auth + digest-image config errors are declared to fire at RUN START, before
    any sandbox session is acquired — never at plugin import (so a marketplace/plugin-spec or
    import-graph read that merely imports the module never needs creds). The ``crash_resume``
    registration meta is recycle-class and read ONCE at registration, so it is sourced HERE from a
    model that shares the ``TAI_AGENTS_CLAUDE_`` prefix (``TAI_AGENTS_CLAUDE_CRASH_RESUME`` still
    controls it) but declares only this one defaulted field. ``registry_exclude`` keeps this
    internal reader out of the settings registry — the canonical ``ClaudeCodeSettings`` remains
    the declared group that owns ``crash_resume`` and its recycle disposition.
    """

    registry_exclude: ClassVar[bool] = True

    model_config = SettingsConfigDict(env_prefix="TAI_AGENTS_CLAUDE_")

    crash_resume: bool = Field(default=False, json_schema_extra={"reload": "recycle"})


def claude_code_crash_resume() -> bool:
    """Read the ``crash_resume`` recycle-class setting for the registration meta, skipping full validation.

    Runs WITHOUT the full ``ClaudeCodeSettings`` validation — importing the agent module
    must not require creds/image.
    """
    return _CrashResumeMeta().crash_resume


@settings_cache
def claude_code_settings() -> ClaudeCodeSettings:
    """The cached full :class:`ClaudeCodeSettings`, read from the environment."""
    return ClaudeCodeSettings()  # type: ignore[call-arg]  # required fields come from env
