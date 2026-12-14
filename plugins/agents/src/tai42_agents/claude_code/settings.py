"""The deployment's settings of the ``claude_code`` agent kind, ``TAI_AGENTS_CLAUDE_*``."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import SettingsConfigDict, SettingsError
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_agents.claude_code.connector import KIND_NAME, engine_settings_refusals, variable_refusal

ENV_PREFIX = "TAI_AGENTS_CLAUDE_"
CONNECTIONS_SETTING = f"{ENV_PREFIX}CONNECTIONS"
SIGNIN_FALLBACK_SETTING = f"{ENV_PREFIX}DEPLOYMENT_CREDENTIAL"

_DIGEST_RE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")


class SharedConnection(BaseModel):
    """A shared connection the engine receives, and the environment variable it reads it as."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connection_id: str = Field(min_length=1)
    env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")


class ClaudeCodeSettings(TaiBaseSettings):
    """What a deployment says for the ``claude_code`` kind."""

    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX)

    base_image: str = Field(
        description="The image a session's engine runs on, by digest: <name>@sha256:<64 hex>.",
    )
    # The platform reads and refuses this value: it is a credential of the kind's sign-in connector.
    deployment_credential: SecretStr | None = Field(
        default=None,
        description=(
            "The model credential the deployment pays for, an object {way, fields}: a turn runs under it where its "
            "owner has no connection."
        ),
    )
    connections: list[SharedConnection] = Field(
        default_factory=list,
        description=(
            "The shared connections the engine receives, [{connection_id, env}]: env is the environment variable "
            "the engine reads the connection as."
        ),
    )
    model: str | None = Field(
        default=None,
        description="The model a template that names none runs; unset, Claude Code's default.",
    )
    max_turns: int = Field(
        default=100,
        gt=0,
        description="The most model turns one reply may take: a template's default and its bound.",
    )
    max_budget_usd: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description="The most one reply may cost, in USD: a template's default and its bound; unset, no bound.",
    )
    turn_timeout_seconds: int = Field(
        default=3600,
        gt=0,
        description="The longest a turn's engine runs.",
    )
    exec_timeout_seconds: int = Field(
        default=60,
        gt=0,
        description="The deadline of each one-shot command the kind runs in a session.",
    )
    lock_wait_interval_seconds: float = Field(
        default=0.2,
        gt=0,
        allow_inf_nan=False,
        description="How often an engine process refused the home's engine lock tries again.",
    )
    frame_max_bytes: int = Field(
        default=262144,
        gt=0,
        description="The largest frame of the engine protocol; a larger value travels as a workspace file.",
    )
    exec_output_bytes: int = Field(
        default=786432,
        gt=0,
        description=(
            "The most output one command of the kind's passes; set it under the sandbox's "
            "TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES, which kills a command that passes it."
        ),
    )
    settings: dict[str, Any] | None = Field(
        default=None,
        description="A Claude Code settings object for every session; its keys win over a template's.",
    )
    sdk_buffer_bytes: int = Field(
        default=1048576,
        gt=0,
        description="The longest line of Claude Code's output the Agent SDK reads.",
    )
    log_tail_lines: int = Field(
        default=20,
        gt=0,
        description="How many of the last lines of a process's log an error carries.",
    )

    @field_validator("base_image")
    @classmethod
    def _refuse_unpinned_image(cls, value: str) -> str:
        if _DIGEST_RE.fullmatch(value) is None:
            raise ValueError(
                f"claude_code base image must be a digest reference '<name>@sha256:<64 hex>', not a bare tag: {value}"
            )
        return value

    @field_validator("connections")
    @classmethod
    def _refuse_taken_variables(cls, value: list[SharedConnection]) -> list[SharedConnection]:
        refusals: list[str] = []
        for name, count in Counter(connection.env for connection in value).items():
            if count > 1:
                refusals.append(f"env {name} is named twice")
            if variable_refusal(name) is not None:
                refusals.append(f"env {name} is a variable of the engine's sign-in way; a turn runs under one way")
        if refusals:
            raise ValueError("\n".join(f"{CONNECTIONS_SETTING}: {refusal}" for refusal in refusals))
        return value

    @field_validator("settings")
    @classmethod
    def _refuse_second_credential(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        refusals = engine_settings_refusals(value or {})
        if refusals:
            raise ValueError("\n".join(f"{ENV_PREFIX}SETTINGS: {refusal}" for refusal in refusals))
        return value


@settings_cache
def claude_code_settings() -> ClaudeCodeSettings:
    """The deployment's :class:`ClaudeCodeSettings`, as the settings now read."""
    return ClaudeCodeSettings()  # type: ignore[call-arg]  # base_image comes from the env


def deployment_settings() -> ClaudeCodeSettings:
    """:func:`claude_code_settings` for a reader whose error a person may see.

    Settings that do not hold raise ``RuntimeError`` naming each variable at fault and none of the values: they
    are the deployment's fault, never a refusal of the template or the session being read.
    """
    try:
        return claude_code_settings()
    except ValidationError as exc:
        names = dict.fromkeys(f"{ENV_PREFIX}{str(error['loc'][0]).upper()}" for error in exc.errors())
        raise RuntimeError(
            f"agent kind {KIND_NAME}: these deployment settings do not hold: {', '.join(names)}"
        ) from exc
    except SettingsError as exc:
        raise RuntimeError(f"agent kind {KIND_NAME}: the deployment settings do not read: {exc}") from exc


__all__ = [
    "CONNECTIONS_SETTING",
    "ENV_PREFIX",
    "SIGNIN_FALLBACK_SETTING",
    "ClaudeCodeSettings",
    "SharedConnection",
    "claude_code_settings",
    "deployment_settings",
]
