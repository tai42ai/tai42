"""The ``kind_settings`` of a ``claude_code`` template: each field's values, refusals and form text."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.errors import UnavailableError

from tai42_agents.claude_code.template import ClaudeCodeKindSettings

pytestmark = pytest.mark.usefixtures("claude_deployment")

_NO_PERSON = "is refused: under it the engine's questions and plan approvals never reach a person"
_CLASSIFIER = (
    "auto is refused: under it Claude Code's classifier decides tool calls in the person's place, and the engine's "
    "questions and plan approvals must reach a person"
)
_AGENT = {"description": "Reviews a change.", "prompt": "Review it."}
_TOOLS_RULE = "kind_settings.engine_tools must be a list of tool names or {type: preset, preset: claude_code}"
_NOT_A_SCHEMA = "kind_settings.output_format.schema is not a JSON schema object"


def _refusals(values: dict[str, Any]) -> list[str]:
    """The texts ``values`` are refused with, each raised on the object as a whole."""
    with pytest.raises(ValidationError) as caught:
        ClaudeCodeKindSettings.model_validate(values)
    errors = caught.value.errors()
    assert {error["loc"] for error in errors} == {()}
    return [error["msg"] for error in errors]


def test_a_template_that_says_nothing():
    values = ClaudeCodeKindSettings.model_validate({}).model_dump(exclude_none=True)
    assert values == {
        "permission_mode": "default",
        "file_checkpointing": {"enabled": False},
        "remote_control": {"enabled": False},
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model", "a-model"),
        ("fallback_model", "another-model"),
        *(("effort", effort) for effort in ("low", "medium", "high", "xhigh", "max")),
        ("thinking", {"type": "adaptive"}),
        *(("thinking", {"type": "adaptive", "display": display}) for display in ("summarized", "omitted")),
        ("thinking", {"type": "enabled", "budget_tokens": 1, "display": "summarized"}),
        ("thinking", {"type": "enabled", "budget_tokens": 1}),
        ("thinking", {"type": "disabled"}),
        ("max_turns", 1),
        ("max_budget_usd", 0.01),
        ("turn_timeout_seconds", 1),
        *(("permission_mode", mode) for mode in ("default", "acceptEdits", "plan")),
        ("engine_tools", ["Read", "Bash"]),
        ("engine_tools", {"type": "preset", "preset": "claude_code"}),
        ("engine_disallowed_tools", ["WebFetch"]),
        ("agents", {"reviewer": _AGENT}),
        (
            "agents",
            {
                "reviewer": {
                    **_AGENT,
                    "tools": ["Read"],
                    "disallowed_tools": ["Bash"],
                    "model": "inherit",
                    "skills": ["review"],
                    "memory": "project",
                    "mcpServers": ["docs", {"own": {"type": "http", "url": "https://mcp.example"}}],
                    "max_turns": 3,
                    "background": True,
                    "effort": "high",
                    "permission_mode": "plan",
                }
            },
        ),
        ("agents", {"reviewer": {**_AGENT, "effort": 5}}),
        ("mcp_servers", {"files": {"type": "stdio", "command": "serve"}}),
        ("mcp_servers", {"files": {"type": "stdio", "command": "serve", "args": ["-v"], "env": {"LEVEL": "1"}}}),
        ("mcp_servers", {"docs": {"type": "sse", "url": "https://mcp.example", "headers": {"X-Team": "acme"}}}),
        ("mcp_servers", {"docs": {"type": "http", "url": "https://mcp.example", "headers": {"X-Team": "acme"}}}),
        ("settings", {"permissions": {"deny": ["WebFetch"]}, "modelOverrides": {}}),
        ("settings", {"env": {"ANTHROPIC_BASE_URL": "https://gateway.example"}}),
        ("settings", {"env": {"HTTPS_PROXY": "http://proxy.example:3128"}}),
        ("settings", {"env": {"ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION": "us-east-1"}}),
        ("settings", {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Team: acme"}}),
        ("slash_commands", {"review": "Review the change.", "a-B_9" + "x" * 59: "Longest name."}),
        ("output_format", {"type": "json_schema", "schema": {"type": "object", "properties": {}}}),
        ("betas", ["context-1m-2025-08-07"]),
        ("task_budget", {"total": 1}),
        ("file_checkpointing", {"enabled": True}),
        ("remote_control", {"enabled": True}),
    ],
)
def test_a_value_a_field_takes(field: str, value: Any):
    taken = ClaudeCodeKindSettings.model_validate({field: value})
    assert taken.model_dump(by_alias=True, exclude_unset=True) == {field: value}


@pytest.mark.parametrize(
    ("values", "refusal"),
    [
        ({"theme": "dark"}, "kind_settings: unknown field theme"),
        ({"plugins": []}, "kind_settings: unknown field plugins"),
        ({"model": 3}, "kind_settings.model should be a valid string"),
        ({"fallback_model": 3}, "kind_settings.fallback_model should be a valid string"),
        ({"effort": "most"}, "kind_settings.effort should be 'low', 'medium', 'high', 'xhigh' or 'max'"),
        ({"thinking": "adaptive"}, "kind_settings.thinking must be an object"),
        ({"thinking": {}}, "kind_settings.thinking.type is required"),
        (
            {"thinking": {"type": "deep"}},
            "kind_settings.thinking.type must be one of 'adaptive', 'enabled', 'disabled'",
        ),
        ({"thinking": {"type": "adaptive", "budget_tokens": 5}}, "kind_settings.thinking: unknown field budget_tokens"),
        ({"thinking": {"type": "enabled"}}, "kind_settings.thinking.budget_tokens is required"),
        *(
            (
                {"thinking": {"type": "enabled", "budget_tokens": budget}},
                "kind_settings.thinking.budget_tokens must be a positive integer",
            )
            for budget in (0, -1, 1.5, "5", True, None)
        ),
        *(
            (
                {"thinking": {**thinking, "display": display}},
                "kind_settings.thinking.display must be summarized or omitted",
            )
            for thinking in ({"type": "adaptive"}, {"type": "enabled", "budget_tokens": 1})
            for display in ("full", "", True)
        ),
        (
            {"thinking": {"type": "disabled", "display": "omitted"}},
            "kind_settings.thinking: unknown field display",
        ),
        *(
            ({"max_turns": turns}, "kind_settings.max_turns must be a positive integer")
            for turns in (0, -1, 1.5, "5", True)
        ),
        *(
            ({"turn_timeout_seconds": seconds}, "kind_settings.turn_timeout_seconds must be a positive integer")
            for seconds in (0, -1, 1.5, "5", True)
        ),
        *(
            ({"max_budget_usd": budget}, "kind_settings.max_budget_usd must be a positive number")
            for budget in (0, -0.5, "5", True, float("inf"), float("nan"))
        ),
        ({"permission_mode": "bypassPermissions"}, f"kind_settings.permission_mode bypassPermissions {_NO_PERSON}"),
        ({"permission_mode": "dontAsk"}, f"kind_settings.permission_mode dontAsk {_NO_PERSON}"),
        ({"permission_mode": "auto"}, f"kind_settings.permission_mode {_CLASSIFIER}"),
        ({"permission_mode": "fast"}, "kind_settings.permission_mode should be 'default', 'acceptEdits' or 'plan'"),
        ({"engine_tools": "Read"}, _TOOLS_RULE),
        ({"engine_tools": [1]}, _TOOLS_RULE),
        ({"engine_tools": {"type": "preset", "preset": "other"}}, _TOOLS_RULE),
        ({"engine_disallowed_tools": "Bash"}, "kind_settings.engine_disallowed_tools should be a valid list"),
        ({"engine_disallowed_tools": [1]}, "kind_settings.engine_disallowed_tools.0 should be a valid string"),
        ({"betas": ["other"]}, "kind_settings.betas.0 should be 'context-1m-2025-08-07'"),
        *(
            ({"task_budget": {"total": total}}, "kind_settings.task_budget.total must be a positive integer")
            for total in (0, 1.5, "5")
        ),
        ({"task_budget": {}}, "kind_settings.task_budget.total is required"),
        ({"file_checkpointing": True}, "kind_settings.file_checkpointing must be an object"),
        (
            {"file_checkpointing": {"enabled": "yes"}},
            "kind_settings.file_checkpointing.enabled should be a valid boolean",
        ),
        ({"remote_control": True}, "kind_settings.remote_control must be an object"),
        ({"remote_control": {"enabled": 1}}, "kind_settings.remote_control.enabled should be a valid boolean"),
    ],
)
def test_a_value_a_field_refuses(values: dict[str, Any], refusal: str):
    assert _refusals(values) == [refusal]


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ({"description": 1}, "description should be a valid string"),
        ({"prompt": 1}, "prompt should be a valid string"),
        ({"tools": "Read"}, "tools should be a valid list"),
        ({"tools": [1]}, "tools.0 should be a valid string"),
        ({"disallowed_tools": "Bash"}, "disallowed_tools should be a valid list"),
        ({"model": 1}, "model should be a valid string"),
        ({"model": ""}, "model must name a model"),
        ({"model": " "}, "model must name a model"),
        ({"skills": "review"}, "skills should be a valid list"),
        ({"memory": "team"}, "memory should be 'user', 'project' or 'local'"),
        ({"mcpServers": "docs"}, "mcpServers should be a valid list"),
        ({"mcpServers": ["docs", 1]}, "mcpServers.1 must be a server's name or an object {name: config}"),
        *(({"max_turns": turns}, "max_turns must be a positive integer") for turns in ("3", 0, -1)),
        ({"background": "yes"}, "background should be a valid boolean"),
        ({"effort": "most"}, "effort must be low, medium, high, xhigh, max or an integer"),
        ({"permission_mode": "bypassPermissions"}, f"permission_mode bypassPermissions {_NO_PERSON}"),
        ({"permission_mode": "dontAsk"}, f"permission_mode dontAsk {_NO_PERSON}"),
        ({"permission_mode": "auto"}, f"permission_mode {_CLASSIFIER}"),
        ({"permission_mode": "fast"}, "permission_mode should be 'default', 'acceptEdits' or 'plan'"),
        ({"initialPrompt": "Go."}, "initialPrompt is not a known field"),
    ],
)
def test_a_subagent_value_refused(change: dict[str, Any], refusal: str):
    assert _refusals({"agents": {"reviewer": {**_AGENT, **change}}}) == [f"kind_settings.agents.reviewer: {refusal}"]


def test_a_subagent_without_its_required_fields():
    assert _refusals({"agents": {"reviewer": {}, "other": "x"}}) == [
        "kind_settings.agents.reviewer: description is required",
        "kind_settings.agents.reviewer: prompt is required",
        "kind_settings.agents.other must be an object",
    ]


@pytest.mark.parametrize(
    ("server", "refusal"),
    [
        ({"command": "serve"}, "type is required"),
        ({"type": "sdk", "name": "docs"}, "type must be one of 'stdio', 'sse', 'http'"),
        ({"type": "stdio"}, "command is required"),
        ({"type": "stdio", "command": 1}, "command should be a valid string"),
        ({"type": "stdio", "command": "serve", "args": "-v"}, "args should be a valid list"),
        ({"type": "stdio", "command": "serve", "env": {"LEVEL": 1}}, "env.LEVEL should be a valid string"),
        ({"type": "stdio", "command": "serve", "url": "x"}, "url is not a known field"),
        ({"type": "sse"}, "url is required"),
        ({"type": "sse", "url": "https://mcp.example", "headers": []}, "headers must be an object"),
        ({"type": "http", "url": 1}, "url should be a valid string"),
        ({"type": "http", "url": "https://mcp.example", "command": "x"}, "command is not a known field"),
    ],
)
def test_an_mcp_server_refused(server: dict[str, Any], refusal: str):
    assert _refusals({"mcp_servers": {"docs": server}}) == [f"kind_settings.mcp_servers.docs: {refusal}"]


def test_an_mcp_server_under_the_bridge_servers_name():
    assert _refusals({"mcp_servers": {"tai42": {"type": "stdio", "command": "serve"}}}) == [
        "kind_settings.mcp_servers: tai42 is the bridge server's name"
    ]


@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        ("{}", " must be an object"),
        ({"env": []}, ".env: must be an object of variables"),
        (
            {"env": {"ANTHROPIC_API_KEY": "k"}},
            ".env.ANTHROPIC_API_KEY: a variable that decides the model credential; "
            "a turn runs under one model credential",
        ),
        (
            {"env": {"AWS_REGION": "us-east-1"}},
            ".env.AWS_REGION: a field of the credential's way; the way carries it, never a setting",
        ),
        (
            {"env": {"CLAUDE_CODE_USE_VERTEX": "1"}},
            ".env.CLAUDE_CODE_USE_VERTEX: the provider is the credential's way; connect with one of these ways "
            'instead: "Google Cloud Agent Platform service account", "Google Cloud Agent Platform through a gateway"',
        ),
        (
            {"env": {"CLAUDE_CODE_SKIP_VERTEX_AUTH": "1"}},
            ".env.CLAUDE_CODE_SKIP_VERTEX_AUTH: the provider is the credential's way; connect with one of these ways "
            'instead: "Google Cloud Agent Platform through a gateway"',
        ),
        (
            {"env": {"AWS_PROFILE": "work"}},
            ".env.AWS_PROFILE: a variable that decides the model credential; a turn runs under one model credential",
        ),
        (
            {"env": {"AWS_ENDPOINT_URL": "https://elsewhere.example"}},
            ".env.AWS_ENDPOINT_URL: a variable of the model's provider; the provider is the credential's way",
        ),
        *(
            ({name: "x"}, f".{name}: {name} is a second model credential; a turn runs under one")
            for name in ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh")
        ),
    ],
)
def test_a_claude_code_settings_object_refused(settings: Any, refusal: str):
    assert _refusals({"settings": settings}) == [f"kind_settings.settings{refusal}"]


def test_every_refused_entry_of_a_settings_object_is_told():
    assert _refusals({"settings": {"env": {"ANTHROPIC_API_KEY": "k"}, "apiKeyHelper": "x"}}) == [
        "kind_settings.settings.env.ANTHROPIC_API_KEY: a variable that decides the model credential; "
        "a turn runs under one model credential",
        "kind_settings.settings.apiKeyHelper: apiKeyHelper is a second model credential; a turn runs under one",
    ]


@pytest.mark.parametrize("name", ["", "a b", "a/b", "é", "review\n", "x" * 65])
def test_a_slash_command_name_refused(name: str):
    assert _refusals({"slash_commands": {"review": "Review.", name: "Other."}}) == [
        f"kind_settings.slash_commands: {name} is not a command name ([A-Za-z0-9_-]{{1,64}})"
    ]


def test_a_slash_command_that_is_no_text():
    assert _refusals({"slash_commands": {"review": 1}}) == [
        "kind_settings.slash_commands.review should be a valid string"
    ]


@pytest.mark.parametrize(
    ("output_format", "refusal"),
    [
        ({"type": "json_schema", "schema": "object"}, _NOT_A_SCHEMA),
        ({"type": "json_schema", "schema": {"type": "record"}}, _NOT_A_SCHEMA),
        (
            {"type": "json_schema", "schema": {"type": "object", "properties": {"note": {}}}},
            "kind_settings.output_format.schema: schema node at $.properties.note has no 'type' and nothing to infer "
            "one from; it is not representable",
        ),
        *(
            (
                {"type": "json_schema", "schema": schema},
                "kind_settings.output_format.schema: the root must have type object",
            )
            for schema in (
                {"type": "string"},
                {"type": "array", "items": {"type": "string"}},
                {"type": ["object", "null"], "properties": {}},
                {"anyOf": [{"type": "object", "properties": {}}]},
                {"$ref": "#/$defs/note", "$defs": {"note": {"type": "object", "properties": {}}}},
            )
        ),
        ({"type": "json_schema"}, "kind_settings.output_format.schema is required"),
        ({"type": "text", "schema": {"type": "object"}}, "kind_settings.output_format.type should be 'json_schema'"),
        (
            {"type": "json_schema", "schema": {"type": "object"}, "json_schema": {}},
            "kind_settings.output_format: unknown field json_schema",
        ),
    ],
)
def test_an_output_format_refused(output_format: dict[str, Any], refusal: str):
    assert _refusals({"output_format": output_format}) == [refusal]


def test_max_turns_at_and_over_the_deployments_bound(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_MAX_TURNS", "7")
    assert ClaudeCodeKindSettings.model_validate({"max_turns": 7}).max_turns == 7
    assert _refusals({"max_turns": 8}) == [
        "kind_settings.max_turns 8 is above the deployment bound TAI_AGENTS_CLAUDE_MAX_TURNS (7)"
    ]


def test_max_budget_usd_at_and_over_the_deployments_bound(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_MAX_BUDGET_USD", "2.5")
    assert ClaudeCodeKindSettings.model_validate({"max_budget_usd": 2.5}).max_budget_usd == 2.5
    assert _refusals({"max_budget_usd": 2.51}) == [
        "kind_settings.max_budget_usd 2.51 is above the deployment bound TAI_AGENTS_CLAUDE_MAX_BUDGET_USD (2.5)"
    ]
    assert _refusals({"max_budget_usd": 3}) == [
        "kind_settings.max_budget_usd 3 is above the deployment bound TAI_AGENTS_CLAUDE_MAX_BUDGET_USD (2.5)"
    ]


def test_any_max_budget_usd_stands_where_the_deployment_sets_no_bound():
    assert ClaudeCodeKindSettings.model_validate({"max_budget_usd": 1e9}).max_budget_usd == 1e9


@pytest.mark.parametrize("bounded", [{"max_turns": 1}, {"max_budget_usd": 1}])
def test_a_bound_the_deployments_settings_cannot_give_is_no_refusal_of_the_template(
    monkeypatch: pytest.MonkeyPatch, bounded: dict[str, Any]
):
    monkeypatch.delenv("TAI_AGENTS_CLAUDE_BASE_IMAGE")
    with pytest.raises(UnavailableError) as caught:
        ClaudeCodeKindSettings.model_validate(bounded)
    assert str(caught.value) == (
        "agent kind claude_code: these deployment settings do not hold: TAI_AGENTS_CLAUDE_BASE_IMAGE: Field required"
    )


def test_the_turn_timeout_stands_directly_after_the_cost_limit():
    fields = list(ClaudeCodeKindSettings.model_json_schema()["properties"])
    assert fields[fields.index("max_budget_usd") + 1] == "turn_timeout_seconds"


def test_each_fields_label_and_description():
    schema = ClaudeCodeKindSettings.model_json_schema()
    assert schema["additionalProperties"] is False
    assert {name: (field["title"], field["description"]) for name, field in schema["properties"].items()} == {
        "model": (
            "Model",
            "The model Claude Code runs on, as your provider names it (an id, an alias, an inference profile or a "
            "deployment name). Leave empty for the deployment's default.",
        ),
        "fallback_model": (
            "Fallback model",
            "The model Claude Code switches to when the model above is overloaded.",
        ),
        "effort": ("Effort", "How much reasoning effort Claude Code spends on each reply."),
        "thinking": (
            "Thinking",
            "Whether Claude Code thinks before it answers: adaptive, enabled with a token budget, or disabled; and "
            "whether its thinking text is streamed as it thinks (summarized) or not returned at all (omitted, the "
            "newer models' default).",
        ),
        "max_turns": (
            "Max model turns per reply",
            "How many times Claude Code may call the model while answering one message, at most the deployment's "
            "bound.",
        ),
        "max_budget_usd": (
            "Max cost per run of Claude Code (USD)",
            "The most one run of Claude Code may spend before it stops. Claude Code counts it itself, over every reply "
            "that run serves, which are many where the session keeps it running between turns. Past the limit, the "
            "next reply with no background work open starts a new run and a new count.",
        ),
        "turn_timeout_seconds": (
            "Turn timeout (seconds)",
            "The longest Claude Code runs in one turn before it is stopped. Leave empty for the deployment's default.",
        ),
        "permission_mode": (
            "Permission mode",
            "How Claude Code starts: asking before risky tools (default), accepting file edits without asking, or "
            "planning until the plan is approved.",
        ),
        "engine_tools": (
            "Claude Code tools",
            "Which of Claude Code's own tools exist in the session. Leave empty for all of them; the platform's tools "
            "are chosen above.",
        ),
        "engine_disallowed_tools": ("Disabled Claude Code tools", "Claude Code tools the session never has."),
        "agents": (
            "Subagents",
            "Claude Code subagents the session defines, each with its description and prompt.",
        ),
        "mcp_servers": (
            "MCP servers",
            "MCP servers Claude Code loads in the session: a command run inside it, or a server's address.",
        ),
        "settings": (
            "Claude Code settings",
            "A Claude Code settings object: permission rules, hooks, and the rest, as in a settings file.",
        ),
        "slash_commands": (
            "Slash commands",
            "Commands the person can type as /name; each is a markdown prompt.",
        ),
        "output_format": ("Structured output", "A JSON schema every reply also answers in."),
        "betas": ("API betas", "Anthropic API beta features Claude Code enables."),
        "task_budget": (
            "Task budget (tokens)",
            "A token budget the model is told of, so it paces its tool use and wraps up before the limit.",
        ),
        "file_checkpointing": (
            "File checkpointing",
            "Keep a checkpoint of each file Claude Code changes, so a rewind of the session restores the files as "
            "well as the conversation.",
        ),
        "remote_control": (
            "Owner terminal (Remote Control)",
            "Reach this session's Claude Code from claude.ai/code and the Claude mobile app under the session's id. "
            "Needs a Claude Code connection made with the Claude sign-in. After the session opens, wakes, moves to a "
            "new version or is rewound, the terminal is reachable from its next message on, and stays reachable "
            'between messages only with "Keep running between turns".',
        ),
    }
