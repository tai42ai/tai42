"""What a template's ``kind_settings`` say to the ``claude_code`` kind: each field, its form text and its refusals.

Values are read strictly: the platform stores them as they were sent. Every refusal leads with the
field's path from ``kind_settings`` and is raised on the object as a whole, so the platform's own path
never stands in front of a second one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Literal, LiteralString, NoReturn

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    model_validator,
)
from pydantic_core import ErrorDetails, InitErrorDetails, PydanticCustomError
from tai42_kit.utils.data.json_schema_util import (
    InvalidJsonSchemaError,
    NonPortableSchemaError,
    check_json_schema,
    to_portable_schema,
)

from tai42_agents.claude_code.connector import engine_settings_refusals
from tai42_agents.claude_code.engine.bridge_names import BRIDGE_SERVER_NAME
from tai42_agents.claude_code.engine.env_prefix import ENV_PREFIX
from tai42_agents.claude_code.settings import deployment_settings

_COMMAND_NAME = "[A-Za-z0-9_-]{1,64}"

# The validation context of a stored template's values.
_STORED: dict[str, bool] = {"stored": True}

Effort = Literal["low", "medium", "high", "xhigh", "max"]

# How a refusal's rule joins the path of the value it is about.
_OF_VALUE = "refused_value"
_OF_ENTRY = "refused_entry"
_OF_MEMBER = "refused_member"
_JOINS = {_OF_ENTRY: ": ", _OF_MEMBER: "."}

# The fields whose values the template names; a refusal inside one leads with that name.
_NAMED_FIELDS = ("agents", "mcp_servers")


def _refused(join: LiteralString, rule: str) -> PydanticCustomError:
    return PydanticCustomError(join, "{rule}", {"rule": rule})


def _refuse_each(join: LiteralString, rules: Iterable[str], value: object) -> None:
    """Raise every one of ``rules`` as a refusal of ``value``; nothing where there is none."""
    errors = [InitErrorDetails(type=_refused(join, rule), input=value) for rule in rules]
    if errors:
        raise ValidationError.from_exception_data("kind_settings", errors)


def _one_rule(rule: str) -> WrapValidator:
    """Every way the annotated type refuses a value, told as the one ``rule``."""

    def validate(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        try:
            return handler(value)
        except ValidationError:
            raise _refused(_OF_VALUE, rule) from None

    return WrapValidator(validate)


PositiveInteger = Annotated[int, Field(gt=0), _one_rule("must be a positive integer")]


def _refuse_above_bound(value: float, name: str, bound: float) -> None:
    if value > bound:
        raise _refused(
            _OF_VALUE, f"{_number(value)} is above the deployment bound {ENV_PREFIX}{name} ({_number(bound)})"
        )


def _number(value: float) -> str:
    return str(int(value)) if value == int(value) else str(value)


def _within_max_turns(value: int) -> int:
    _refuse_above_bound(value, "MAX_TURNS", deployment_settings().max_turns)
    return value


def _within_max_budget(value: float) -> float:
    bound = deployment_settings().max_budget_usd
    if bound is not None:
        _refuse_above_bound(value, "MAX_BUDGET_USD", bound)
    return value


def _refuse_unasking_mode(value: Any) -> Any:
    if value in ("bypassPermissions", "dontAsk"):
        raise _refused(
            _OF_VALUE,
            f"{value} is refused: under it the engine's questions and plan approvals never reach a person",
        )
    if value == "auto":
        raise _refused(
            _OF_VALUE,
            "auto is refused: under it Claude Code's classifier decides tool calls in the person's place, and the "
            "engine's questions and plan approvals must reach a person",
        )
    return value


PermissionMode = Annotated[Literal["default", "acceptEdits", "plan"], BeforeValidator(_refuse_unasking_mode)]


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


ThinkingDisplay = Annotated[Literal["summarized", "omitted"], _one_rule("must be summarized or omitted")]


class AdaptiveThinking(_Settings):
    type: Literal["adaptive"]
    display: ThinkingDisplay | None = None


class EnabledThinking(_Settings):
    type: Literal["enabled"]
    budget_tokens: PositiveInteger
    display: ThinkingDisplay | None = None


class DisabledThinking(_Settings):
    type: Literal["disabled"]


Thinking = Annotated[
    AdaptiveThinking | EnabledThinking | DisabledThinking,
    Field(discriminator="type"),
]


class EngineToolsPreset(_Settings):
    type: Literal["preset"]
    preset: Literal["claude_code"]


EngineTools = Annotated[
    list[str] | EngineToolsPreset,
    _one_rule("must be a list of tool names or {type: preset, preset: claude_code}"),
]


def _refuse_blank_model(value: str) -> str:
    if not value.strip():
        raise _refused(_OF_VALUE, "must name a model")
    return value


class Subagent(_Settings):
    description: str
    prompt: str
    tools: list[str] | None = None
    disallowed_tools: list[str] | None = None
    model: Annotated[str, AfterValidator(_refuse_blank_model)] | None = None
    skills: list[str] | None = None
    memory: Literal["user", "project", "local"] | None = None
    mcpServers: (
        list[Annotated[str | dict[str, Any], _one_rule("must be a server's name or an object {name: config}")]] | None
    ) = None
    max_turns: PositiveInteger | None = None
    background: bool | None = None
    effort: Annotated[Effort | int, _one_rule("must be low, medium, high, xhigh, max or an integer")] | None = None
    permission_mode: PermissionMode | None = None


class StdioServer(_Settings):
    type: Literal["stdio"]
    command: str
    args: list[str] | None = None
    env: dict[str, str] | None = None


class SseServer(_Settings):
    type: Literal["sse"]
    url: str
    headers: dict[str, str] | None = None


class HttpServer(_Settings):
    type: Literal["http"]
    url: str
    headers: dict[str, str] | None = None


McpServer = Annotated[
    StdioServer | SseServer | HttpServer,
    Field(discriminator="type"),
]


def _refuse_bridge_name(value: dict[str, McpServer]) -> dict[str, McpServer]:
    if BRIDGE_SERVER_NAME in value:
        raise _refused(_OF_ENTRY, f"{BRIDGE_SERVER_NAME} is the bridge server's name")
    return value


def _refuse_second_credential(value: dict[str, Any]) -> dict[str, Any]:
    _refuse_each(_OF_MEMBER, engine_settings_refusals(value), value)
    return value


def _refuse_command_names(value: dict[str, str]) -> dict[str, str]:
    unnamed = [name for name in value if re.fullmatch(_COMMAND_NAME, name) is None]
    _refuse_each(_OF_ENTRY, (f"{name} is not a command name ({_COMMAND_NAME})" for name in unnamed), value)
    return value


def _refuse_unusable_schema(value: dict[str, Any], info: ValidationInfo) -> dict[str, Any]:
    if info.context is _STORED:
        return value
    try:
        check_json_schema(value)
    except InvalidJsonSchemaError:
        raise _refused(_OF_VALUE, "is not a JSON schema object") from None
    try:
        sent = to_portable_schema(value)
    except NonPortableSchemaError as exc:
        raise _refused(_OF_ENTRY, str(exc)) from None
    # Claude Code gives the model the schema as a tool's input, which the model's API takes as an object alone.
    if sent.get("type") != "object":
        raise _refused(_OF_ENTRY, "the root must have type object")
    return value


class OutputFormat(_Settings):
    type: Literal["json_schema"]
    json_schema: Annotated[
        dict[str, Any], _one_rule("is not a JSON schema object"), AfterValidator(_refuse_unusable_schema)
    ] = Field(alias="schema")


class TaskBudget(_Settings):
    total: PositiveInteger


class Switch(_Settings):
    enabled: bool = False


class ClaudeCodeKindSettings(_Settings):
    """What a template tells Claude Code; a field left out takes the deployment's default, or Claude Code's own."""

    model: str | None = Field(
        default=None,
        title="Model",
        description=(
            "The model Claude Code runs on, as your provider names it (an id, an alias, an inference profile or a "
            "deployment name). Leave empty for the deployment's default."
        ),
    )
    fallback_model: str | None = Field(
        default=None,
        title="Fallback model",
        description="The model Claude Code switches to when the model above is overloaded.",
    )
    effort: Effort | None = Field(
        default=None,
        title="Effort",
        description="How much reasoning effort Claude Code spends on each reply.",
    )
    thinking: Thinking | None = Field(
        default=None,
        title="Thinking",
        description=(
            "Whether Claude Code thinks before it answers: adaptive, enabled with a token budget, or disabled; and "
            "whether its thinking text is streamed as it thinks (summarized) or not returned at all (omitted, the "
            "newer models' default)."
        ),
    )
    max_turns: Annotated[PositiveInteger, AfterValidator(_within_max_turns)] | None = Field(
        default=None,
        title="Max model turns per reply",
        description=(
            "How many times Claude Code may call the model while answering one message, at most the deployment's bound."
        ),
    )
    max_budget_usd: (
        Annotated[
            float,
            Field(gt=0, allow_inf_nan=False),
            _one_rule("must be a positive number"),
            AfterValidator(_within_max_budget),
        ]
        | None
    ) = Field(
        default=None,
        title="Max cost per run of Claude Code (USD)",
        description=(
            "The most one run of Claude Code may spend before it stops. Claude Code counts it itself, over every reply "
            "that run serves, which are many where the session keeps it running between turns. Past the limit, the "
            "next reply with no background work open starts a new run and a new count."
        ),
    )
    turn_timeout_seconds: PositiveInteger | None = Field(
        default=None,
        title="Turn timeout (seconds)",
        description=(
            "The longest Claude Code runs in one turn before it is stopped. Leave empty for the deployment's default."
        ),
    )
    permission_mode: PermissionMode = Field(
        default="default",
        title="Permission mode",
        description=(
            "How Claude Code starts: asking before risky tools (default), accepting file edits without asking, or "
            "planning until the plan is approved."
        ),
    )
    engine_tools: EngineTools | None = Field(
        default=None,
        title="Claude Code tools",
        description=(
            "Which of Claude Code's own tools exist in the session. Leave empty for all of them; the platform's "
            "tools are chosen above."
        ),
    )
    engine_disallowed_tools: list[str] | None = Field(
        default=None,
        title="Disabled Claude Code tools",
        description="Claude Code tools the session never has.",
    )
    agents: dict[str, Subagent] | None = Field(
        default=None,
        title="Subagents",
        description="Claude Code subagents the session defines, each with its description and prompt.",
    )
    mcp_servers: Annotated[dict[str, McpServer], AfterValidator(_refuse_bridge_name)] | None = Field(
        default=None,
        title="MCP servers",
        description="MCP servers Claude Code loads in the session: a command run inside it, or a server's address.",
    )
    settings: Annotated[dict[str, Any], AfterValidator(_refuse_second_credential)] | None = Field(
        default=None,
        title="Claude Code settings",
        description="A Claude Code settings object: permission rules, hooks, and the rest, as in a settings file.",
    )
    slash_commands: Annotated[dict[str, str], AfterValidator(_refuse_command_names)] | None = Field(
        default=None,
        title="Slash commands",
        description="Commands the person can type as /name; each is a markdown prompt.",
    )
    output_format: OutputFormat | None = Field(
        default=None,
        title="Structured output",
        description="A JSON schema every reply also answers in.",
    )
    betas: list[Literal["context-1m-2025-08-07"]] | None = Field(
        default=None,
        title="API betas",
        description="Anthropic API beta features Claude Code enables.",
    )
    task_budget: TaskBudget | None = Field(
        default=None,
        title="Task budget (tokens)",
        description="A token budget the model is told of, so it paces its tool use and wraps up before the limit.",
    )
    file_checkpointing: Switch = Field(
        default=Switch(),
        title="File checkpointing",
        description=(
            "Keep a checkpoint of each file Claude Code changes, so a rewind of the session restores the files as "
            "well as the conversation."
        ),
    )
    remote_control: Switch = Field(
        default=Switch(),
        title="Owner terminal (Remote Control)",
        description=(
            "Reach this session's Claude Code from claude.ai/code and the Claude mobile app under the session's id. "
            "Needs a Claude Code connection made with the Claude sign-in. After the session opens, wakes, moves to a "
            "new version or is rewound, the terminal is reachable from its next message on, and stays reachable "
            'between messages only with "Keep running between turns".'
        ),
    )

    @classmethod
    def of_stored(cls, values: Mapping[str, Any]) -> ClaudeCodeKindSettings:
        """The settings of a template the platform stored, read against the deployment's bounds as they now stand.

        The output schema is taken as its save checked it: that check is the costly one.
        """
        return cls.model_validate(values, context=_STORED)

    @model_validator(mode="wrap")
    @classmethod
    def _tell_refusals_by_path(cls, value: Any, handler: ModelWrapValidatorHandler[ClaudeCodeKindSettings]) -> Any:
        try:
            return handler(value)
        except ValidationError as exc:
            _refuse_by_path(exc)


def _refuse_by_path(exc: ValidationError) -> NoReturn:
    errors = [
        InitErrorDetails(type=_refused(_OF_VALUE, _refusal(error)), input=error["input"]) for error in exc.errors()
    ]
    raise ValidationError.from_exception_data(exc.title, errors) from None


def _refusal(error: ErrorDetails) -> str:
    """One refusal: the value's path from ``kind_settings``, then the rule it breaks."""
    path = _value_path(error)
    unknown = error["type"] == "extra_forbidden"
    if path and path[0] in _NAMED_FIELDS and len(path) > 2:
        rule = " is not a known field" if unknown else _joined_rule(error)
        return f"kind_settings.{path[0]}.{path[1]}: {'.'.join(path[2:])}{rule}"
    if unknown:
        *parent, name = ("kind_settings", *path)
        return f"{'.'.join(parent)}: unknown field {name}"
    return f"{'.'.join(('kind_settings', *path))}{_joined_rule(error)}"


def _value_path(error: ErrorDetails) -> tuple[str, ...]:
    """The path as the template writes it: without the chosen variant, which pydantic's location names."""
    match error["loc"]:
        case ("thinking", _, *rest):
            loc = ("thinking", *rest)
        case ("mcp_servers", name, _, *rest):
            loc = ("mcp_servers", name, *rest)
        case loc:
            pass
    if error["type"] in ("union_tag_invalid", "union_tag_not_found"):
        loc = (*loc, "type")
    return tuple(str(part) for part in loc)


def _joined_rule(error: ErrorDetails) -> str:
    match error["type"]:
        case "missing" | "union_tag_not_found":
            return " is required"
        case "union_tag_invalid":
            return f" must be one of {error.get('ctx', {})['expected_tags']}"
        case "model_type" | "model_attributes_type" | "dict_type":
            return " must be an object"
        case kind:
            return f"{_JOINS.get(kind, ' ')}{error['msg'].removeprefix('Input ')}"


__all__ = ["ClaudeCodeKindSettings"]
