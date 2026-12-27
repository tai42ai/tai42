"""One connect's options: every member of the SDK's dataclass, the subagents, the settings, and every refusal."""

from __future__ import annotations

import asyncio
import json
from dataclasses import MISSING, fields
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import AgentDefinition, ClaudeAgentOptions, HookMatcher, PermissionResultAllow
from claude_agent_sdk.types import HookEvent, McpServerConfig

from tai42_agents.claude_code.engine.options import COMPOSED_OPTIONS, build_options

from ._claude_sdk_fake import Connected, ScriptedClaude

WORKSPACE = Path("/srv/sessions/a-workspace")
HOME = Path("/session/home")
CLI = "/opt/claude"

SYSTEM_PROMPT = {
    "type": "preset",
    "preset": "claude_code",
    "append": (
        "You run inside a hosted session of this platform. The project is /srv/sessions/a-workspace, shared with the "
        "person through the\n"
        "platform; your own home is /session/home and is private to this session. The platform's tools are the "
        "MCP server\n"
        '"tai42": call them as any tool. Files the person sends you are under '
        "/srv/sessions/a-workspace/.inbox/<turn>/. To ask the person\n"
        "something, use AskUserQuestion; to have a plan approved, use plan mode. Background commands and agents "
        "keep running\n"
        "after your reply and their results reach the person when they finish."
    ),
}
FIXED_ENVIRONMENT = {
    "HOME": "/session/home",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "DISABLE_AUTOUPDATER": "1",
    "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1",
    "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
}

#: A value for each option the holder composes.
COMPOSED: dict[str, Any] = {
    "model": "a-model",
    "fallback_model": "another-model",
    "effort": "high",
    "thinking": {"type": "enabled", "budget_tokens": 2048, "display": "summarized"},
    "max_turns": 7,
    "max_budget_usd": 1.5,
    "permission_mode": "acceptEdits",
    "tools": ["Read"],
    "disallowed_tools": ["WebFetch"],
    "agents": {"reviewer": {"description": "Reviews a change.", "prompt": "Review it."}},
    "mcp_servers": {"docs": {"type": "http", "url": "https://mcp.example"}},
    "settings": {"permissions": {"deny": ["Bash(rm:*)"]}, "language": "en"},
    "plugins": [{"type": "local", "path": "/session/home/.tai42/plugins/linter"}],
    "output_format": {"type": "json_schema", "schema": {"type": "object"}},
    "betas": ["context-1m-2025-08-07"],
    "task_budget": {"total": 5000},
    "enable_file_checkpointing": True,
    "max_buffer_size": 4096,
    "client_app": "tai42-agents/1.0.0",
}

#: The options passed at no connect.
NOT_PASSED = {
    "add_dirs",
    "allowed_tools",
    "continue_conversation",
    "debug_stderr",
    "fork_session",
    "load_timeout_ms",
    "max_thinking_tokens",
    "permission_prompt_tool_name",
    "resume_drops_turn",
    "resume_session_at",
    "sandbox",
    "session_id",
    "session_store",
    "session_store_flush",
    "setting_sources",
    "skills",
    "strict_mcp_config",
    "user",
}


def _ignore(line: str) -> None:
    """Take a line of the log."""


async def _allow(tool_name: str, tool_input: dict[str, Any], context: Any) -> PermissionResultAllow:
    return PermissionResultAllow()


async def _hook(hook_input: Any, tool_use_id: str | None, context: Any) -> Any:
    return {}


def _build(composed: dict[str, Any] | None = None, **platform: Any) -> ClaudeAgentOptions:
    said = {"credentials": {}, "cli_path": CLI, "write_log_line": _ignore} | platform
    return build_options(composed or {}, workspace=WORKSPACE, home=HOME, **said)


def _members(options: ClaudeAgentOptions) -> dict[str, Any]:
    return {field.name: getattr(options, field.name) for field in fields(options)}


def _defaults(names: set[str]) -> dict[str, Any]:
    return {
        field.name: field.default if field.default_factory is MISSING else field.default_factory()
        for field in fields(ClaudeAgentOptions)
        if field.name in names
    }


def test_every_member_of_the_sdks_options_has_its_value():
    bridge: McpServerConfig = {"type": "http", "url": "http://bridge.example"}
    hooks: dict[HookEvent, list[HookMatcher]] = {"PreToolUse": [HookMatcher(matcher="mcp__tai42__.*", hooks=[_hook])]}
    options = _build(
        COMPOSED,
        credentials={"ANTHROPIC_API_KEY": "a-key"},
        resume="a-conversation",
        platform_servers={"tai42": bridge},
        platform_permissions={"blockWritesOutsideWorkingDirectories": True, "allow": ["mcp__tai42__*"]},
        can_use_tool=_allow,
        hooks=hooks,
    )
    settings = {
        "permissions": {
            "deny": ["Bash(rm:*)"],
            "blockWritesOutsideWorkingDirectories": True,
            "allow": ["mcp__tai42__*"],
        },
        "language": "en",
        "apiKeyHelper": "",
    }
    # Equal by name and by number: a member a later release adds fails here until it has its place.
    assert _members(options) | {"settings": json.loads(options.settings or "")} == _defaults(NOT_PASSED) | COMPOSED | {
        "agents": {"reviewer": AgentDefinition(description="Reviews a change.", prompt="Review it.")},
        "can_use_tool": _allow,
        "cli_path": CLI,
        "cwd": WORKSPACE,
        "env": {"ANTHROPIC_API_KEY": "a-key", **FIXED_ENVIRONMENT},
        "extra_args": {"replay-user-messages": None},
        "forward_subagent_text": False,
        "hooks": hooks,
        "include_hook_events": False,
        "include_partial_messages": True,
        "mcp_servers": {"docs": {"type": "http", "url": "https://mcp.example"}, "tai42": bridge},
        "resume": "a-conversation",
        "settings": settings,
        "stderr": _ignore,
        "system_prompt": SYSTEM_PROMPT,
        "verbatim_prompts": False,
    }


def test_a_connect_nothing_is_said_for_holds_the_platforms_options_alone():
    platform = {
        "cli_path": CLI,
        "cwd": WORKSPACE,
        "env": FIXED_ENVIRONMENT,
        "extra_args": {"replay-user-messages": None},
        "include_partial_messages": True,
        "settings": '{"apiKeyHelper": ""}',
        "stderr": _ignore,
        "system_prompt": SYSTEM_PROMPT,
    }
    assert _members(_build()) == _members(ClaudeAgentOptions()) | platform


def test_the_composed_options_are_those_read():
    assert set(COMPOSED) == COMPOSED_OPTIONS


def test_an_option_the_holder_does_not_compose():
    with pytest.raises(ValueError, match=r"^the composed options hold what the engine does not read: cwd, remote$"):
        _build({"model": "a-model", "remote": "x", "cwd": "/"})


def test_the_composed_options_stay_as_they_were():
    before = json.loads(json.dumps(COMPOSED))
    _build(COMPOSED, platform_permissions={"deny": ["WebFetch"]}, platform_servers={"tai42": {"command": "serve"}})
    assert before == COMPOSED


# --- The environment ------------------------------------------------------------------------


def test_no_credential_stands_over_what_the_platform_fixes():
    assert _build(credentials={"HOME": "/elsewhere", "DISABLE_TELEMETRY": "0"}).env == FIXED_ENVIRONMENT


def test_the_composed_settings_variables_are_handed_over_under_the_credential() -> None:
    variables = {"ANTHROPIC_BASE_URL": "https://gateway.example", "HTTPS_PROXY": "http://proxy.example", "LEVEL": 2}
    options = _build(
        {"settings": {"env": {**variables, "A_TOKEN": "a setting's", "DEBUG": True, "HOME": "/elsewhere"}}},
        credentials={"A_TOKEN": "the credential's"},
    )
    assert options.env == {
        "ANTHROPIC_BASE_URL": "https://gateway.example",
        "HTTPS_PROXY": "http://proxy.example",
        "LEVEL": "2",
        "DEBUG": "true",
        "A_TOKEN": "the credential's",
        **FIXED_ENVIRONMENT,
    }


def test_a_settings_file_is_kept_from_the_provider_on_the_login_too_which_stays_read() -> None:
    fixed = {name: value for name, value in FIXED_ENVIRONMENT.items() if "PROVIDER" not in name}
    assert _build(runs_on_login=True).env == {**fixed, "CLAUDE_CODE_HOST_AUTH_ENV_VAR": "ANTHROPIC_AUTH_TOKEN"}


# --- The subagents --------------------------------------------------------------------------


def test_every_field_of_a_subagent():
    agent = {
        "description": "Reviews a change.",
        "prompt": "Review it.",
        "tools": ["Read"],
        "disallowed_tools": ["Bash"],
        "model": "inherit",
        "skills": ["review"],
        "memory": "project",
        "mcpServers": ["docs", {"files": {"command": "serve"}}],
        "max_turns": 3,
        "background": True,
        "effort": "low",
        "permission_mode": "plan",
    }
    assert _build({"agents": {"reviewer": agent}}).agents == {
        "reviewer": AgentDefinition(
            description="Reviews a change.",
            prompt="Review it.",
            tools=["Read"],
            disallowedTools=["Bash"],
            model="inherit",
            skills=["review"],
            memory="project",
            mcpServers=["docs", {"files": {"command": "serve"}}],
            maxTurns=3,
            background=True,
            effort="low",
            permissionMode="plan",
        )
    }


@pytest.mark.parametrize(
    ("agent", "refusal"),
    [
        ({"description": "d", "prompt": "p", "color": "red"}, r"got an unexpected keyword argument 'color'$"),
        ({"description": "d"}, r"missing 1 required positional argument: 'prompt'$"),
    ],
)
def test_a_subagent_the_sdk_does_not_take(agent: dict[str, Any], refusal: str):
    with pytest.raises(TypeError, match=refusal):
        _build({"agents": {"reviewer": agent}})


# --- The settings ---------------------------------------------------------------------------


def _settings(settings: dict[str, Any], permissions: dict[str, Any]) -> Any:
    held = json.loads(_build({"settings": settings}, platform_permissions=permissions).settings or "null")
    assert held.pop("apiKeyHelper") == ""
    return held


def test_the_platforms_permissions_join_the_settings():
    platform = {"blockWritesOutsideWorkingDirectories": True, "allow": ["mcp__tai42__*"]}
    assert _settings({}, platform) == {"permissions": platform}
    said = {"permissions": {"allow": ["Read"], "blockWritesOutsideWorkingDirectories": False}, "language": "en"}
    assert _settings(said, platform) == {
        "permissions": {"allow": ["Read", "mcp__tai42__*"], "blockWritesOutsideWorkingDirectories": True},
        "language": "en",
    }


def test_the_settings_alone():
    assert _settings({"permissions": "none"}, {}) == {"permissions": "none"}
    assert _settings({}, {}) == {}


@pytest.mark.parametrize(
    ("permissions", "refusal"),
    [
        ("none", r"^settings\.permissions is not an object$"),
        ({"allow": "Read"}, r"^settings\.permissions\.allow is not a list$"),
    ],
)
def test_settings_the_platforms_permissions_cannot_join(permissions: Any, refusal: str):
    with pytest.raises(TypeError, match=refusal):
        _settings({"permissions": permissions}, {"allow": ["mcp__tai42__*"]})


# --- The connect ----------------------------------------------------------------------------


def test_the_sdks_client_connects_on_them():
    async def connect() -> None:
        claude = ScriptedClaude()
        lines: list[str] = []
        options = _build(COMPOSED, write_log_line=lines.append, can_use_tool=_allow, resume="a-conversation")
        client = claude.client(options)
        await client.connect()
        claude.write_stderr("a line")
        await client.disconnect()
        assert (await claude.next(Connected)).options is options
        assert (lines, claude.session_id) == (["a line"], "a-conversation")

    asyncio.run(connect())
