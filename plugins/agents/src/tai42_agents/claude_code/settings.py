"""The deployment's settings of the ``claude_code`` agent kind, ``TAI_AGENTS_CLAUDE_*``."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Sequence
from typing import Annotated, Any

from pydantic import (
    AnyHttpUrl,
    Field,
    SecretStr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import ErrorDetails, PydanticCustomError
from pydantic_settings import NoDecode, SettingsConfigDict
from tai42_contract.agent_kinds import ConnectionEntries, ConnectionEntry
from tai42_contract.errors import UnavailableError
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_agents.claude_code.connector import KIND_NAME, engine_settings_refusals, variable_refusal
from tai42_agents.claude_code.engine.env_prefix import ENV_PREFIX
from tai42_agents.claude_code.engine.relay import OUTPUT_BOUND_VARIABLE

CONNECTIONS_SETTING = f"{ENV_PREFIX}CONNECTIONS"
SIGNIN_FALLBACK_SETTING = f"{ENV_PREFIX}DEPLOYMENT_CREDENTIAL"

#: What a command of the kind met where the sandbox cut its output, and the setting that keeps it under that bound.
EXEC_BOUND_PASSED = (
    f"passed the sandbox exec bound; set {OUTPUT_BOUND_VARIABLE} under TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES"
)

_DIGEST_RE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
_URL: TypeAdapter[AnyHttpUrl] = TypeAdapter(AnyHttpUrl)


def _model_service_host(settings: dict[str, Any]) -> str | None:
    """The host a Claude Code ``settings`` object sends the model calls to; ``None`` where it names none."""
    address = settings.get("env", {}).get("ANTHROPIC_BASE_URL")
    if address is None or address == "":
        return None
    try:
        host = _URL.validate_python(address).host
    except ValidationError:
        host = None
    if host is None:
        raise ValueError("env.ANTHROPIC_BASE_URL is not an http or https URL that names a host")
    return host.strip("[]")


class ClaudeConnectionEntry(ConnectionEntry):
    """A shared connection the engine receives, and the environment variable it reads it as."""

    env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")


class ClaudeConnectionEntries(ConnectionEntries, frozen=True):
    """The value of :data:`CONNECTIONS_SETTING`: no variable named twice, none the sign-in's alone."""

    root: Sequence[ClaudeConnectionEntry]

    @model_validator(mode="after")
    def _refuse_taken_variables(self) -> ClaudeConnectionEntries:
        refusals: list[str] = []
        for name, count in Counter(entry.env for entry in self.root).items():
            if count > 1:
                refusals.append(f"env {name} is named twice")
            if variable_refusal(name) is not None:
                refusals.append(
                    f"env {name} decides the engine's credential or provider; a turn takes those from its sign-in alone"
                )
        if refusals:
            # A custom error's text is the rule alone, as the platform tells it behind the setting's name.
            raise PydanticCustomError("connection_entries", "{rule}", {"rule": "; ".join(refusals)})
        return self


class ClaudeCodeSettings(TaiBaseSettings):
    """What a deployment says for the ``claude_code`` kind.

    A validator here raises its reasons one a line and names no setting: ``deployment_settings`` puts the name before
    each.
    """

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
    # The platform reads and refuses this value against ClaudeConnectionEntries and hands its entries to each turn.
    connections: str = Field(
        default="[]",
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
        description=(
            "The most one run of Claude Code may cost, in USD: a template's default and its bound; unset, no bound. "
            "Claude Code counts it itself, over every reply that run serves, which are many where the session keeps it "
            "running between turns. Past the limit, the next reply with no background work open starts a new run and a "
            "new count."
        ),
    )
    turn_timeout_seconds: int = Field(
        default=3600,
        gt=0,
        description="The longest a turn's engine runs.",
        json_schema_extra={"own_of": "agent template"},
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
    settings: Annotated[dict[str, Any] | None, NoDecode] = Field(
        default=None,
        description="A Claude Code settings object for every session; its keys win over a template's.",
    )
    sdk_buffer_bytes: int = Field(
        default=16777216,
        gt=0,
        description="The longest line of Claude Code's output the Agent SDK reads.",
    )
    log_tail_lines: int = Field(
        default=20,
        gt=0,
        description="How many of the last lines of a process's log an error carries.",
    )

    @field_validator("settings", mode="before")
    @classmethod
    def _read_json(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except ValueError as exc:
            raise ValueError(f"not JSON: {exc}") from None

    @field_validator("base_image")
    @classmethod
    def _refuse_unpinned_image(cls, value: str) -> str:
        if _DIGEST_RE.fullmatch(value) is None:
            raise ValueError(
                f"claude_code base image must be a digest reference '<name>@sha256:<64 hex>', not a bare tag: {value}"
            )
        return value

    @field_validator("settings")
    @classmethod
    def _refuse_unusable_settings(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        refusals = engine_settings_refusals(value or {})
        if refusals:
            raise ValueError("\n".join(refusals))
        _model_service_host(value or {})
        return value

    @property
    def model_service_host(self) -> str | None:
        """The host ``settings`` send the model calls to; ``None`` where they name none."""
        return _model_service_host(self.settings or {})


@settings_cache
def claude_code_settings() -> ClaudeCodeSettings:
    """The deployment's :class:`ClaudeCodeSettings`, as the settings now read."""
    return ClaudeCodeSettings()  # type: ignore[call-arg]  # base_image comes from the env


def _reasons(error: ErrorDetails) -> list[str]:
    """Why a setting is refused, each reason behind the setting's name.

    Of what the deployment wrote, a reason quotes the image and a variable's name.
    """
    field, *path = error["loc"]
    setting = ".".join([f"{ENV_PREFIX}{str(field).upper()}", *map(str, path)])
    if error["type"] == "value_error":
        return [f"{setting}: {reason}" for reason in str(error.get("ctx", {})["error"]).splitlines()]
    return [f"{setting}: {error['msg']}"]


def deployment_settings() -> ClaudeCodeSettings:
    """:func:`claude_code_settings` for every reader of the kind.

    Settings that do not hold are the deployment's fault, never a refusal of the template or the session being
    read: they raise ``UnavailableError``, whose text names each setting at fault and why. Nothing is chained to it,
    since pydantic's own error prints the values, the deployment's credential among them.
    """
    try:
        return claude_code_settings()
    except ValidationError as exc:
        reasons = [reason for error in exc.errors() for reason in _reasons(error)]
        raise UnavailableError(
            f"agent kind {KIND_NAME}: these deployment settings do not hold: {'; '.join(reasons)}"
        ) from None


__all__ = [
    "CONNECTIONS_SETTING",
    "EXEC_BOUND_PASSED",
    "SIGNIN_FALLBACK_SETTING",
    "ClaudeCodeSettings",
    "ClaudeConnectionEntries",
    "ClaudeConnectionEntry",
    "claude_code_settings",
    "deployment_settings",
]
