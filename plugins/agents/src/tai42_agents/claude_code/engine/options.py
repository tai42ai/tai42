"""The Agent SDK's options for one connect: what the holder composed, and over it what the platform fixes."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from claude_agent_sdk import AgentDefinition, CanUseTool, ClaudeAgentOptions, HookMatcher, McpServerConfig
from claude_agent_sdk.types import HookEvent

from .appended_text import APPENDED_TEXT

#: The options the holder composes, each by its ``ClaudeAgentOptions`` name.
COMPOSED_OPTIONS: Final = frozenset(
    {
        "agents",
        "betas",
        "client_app",
        "disallowed_tools",
        "effort",
        "enable_file_checkpointing",
        "fallback_model",
        "max_budget_usd",
        "max_buffer_size",
        "max_turns",
        "mcp_servers",
        "model",
        "output_format",
        "permission_mode",
        "plugins",
        "settings",
        "task_budget",
        "thinking",
        "tools",
    }
)

#: The fields of a composed subagent that the SDK's dataclass spells otherwise.
_AGENT_FIELDS: Final = {
    "disallowed_tools": "disallowedTools",
    "max_turns": "maxTurns",
    "permission_mode": "permissionMode",
}

_FIXED_ENVIRONMENT: Final = {
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "DISABLE_AUTOUPDATER": "1",
    # Claude Code writes on the stream whether it is idle, running or waiting for an answer.
    "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1",
}


def build_options(
    composed: Mapping[str, Any],
    *,
    workspace: Path,
    home: Path,
    credentials: Mapping[str, str],
    cli_path: str,
    write_log_line: Callable[[str], None],
    resume: str | None = None,
    resume_session_at: str | None = None,
    platform_servers: Mapping[str, McpServerConfig] | None = None,
    platform_permissions: Mapping[str, bool | list[str]] | None = None,
    can_use_tool: CanUseTool | None = None,
    hooks: dict[HookEvent, list[HookMatcher]] | None = None,
) -> ClaudeAgentOptions:
    """The options of one connect; an option neither side says keeps the SDK's default.

    Args:
        composed: The options the holder composed, as the frame carried them.
        workspace: The project's root, where Claude Code runs.
        home: The home Claude Code runs under, where it keeps its own files.
        credentials: The credential variables of Claude Code's environment, by name.
        cli_path: The Claude Code binary.
        write_log_line: Takes each line Claude Code writes on its stderr.
        resume: The conversation to go on with; ``None`` starts a new one.
        resume_session_at: The entry of that conversation to go on from; ``None`` is its end.
        platform_servers: The platform's own MCP servers, beside the composed ones.
        platform_permissions: What the platform sets in the settings' ``permissions``: a list is added to the
            one there, any other value stands over it.
        can_use_tool: The callback every permission question goes to.
        hooks: The platform's hooks.

    Raises:
        ValueError: ``composed`` holds an option the holder does not compose.
        TypeError: A subagent holds a field the SDK's definition does not, or lacks one it requires; or the
            settings' ``permissions`` hold a value ``platform_permissions`` cannot join.
    """
    if unread := sorted(set(composed) - COMPOSED_OPTIONS):
        raise ValueError(f"the composed options hold what the engine does not read: {', '.join(unread)}")
    options = dict(composed)
    if "agents" in options:
        options["agents"] = {name: _agent_definition(agent) for name, agent in options["agents"].items()}
    settings = _with_permissions(options.get("settings", {}), platform_permissions or {})
    options |= {
        "can_use_tool": can_use_tool,
        "cli_path": cli_path,
        "cwd": workspace,
        "env": {**credentials, "HOME": str(home), **_FIXED_ENVIRONMENT},
        # Claude Code replays each user message it takes in, with what sent it.
        "extra_args": {"replay-user-messages": None},
        "forward_subagent_text": False,
        "hooks": hooks,
        "include_hook_events": False,
        "include_partial_messages": True,
        "mcp_servers": {**options.get("mcp_servers", {}), **(platform_servers or {})},
        "resume": resume,
        "resume_session_at": resume_session_at,
        "settings": json.dumps(settings) if settings else None,
        "stderr": write_log_line,
        "system_prompt": {"type": "preset", "preset": "claude_code", "append": APPENDED_TEXT},
        "verbatim_prompts": False,
    }
    return ClaudeAgentOptions(**options)


def _agent_definition(agent: Mapping[str, Any]) -> AgentDefinition:
    return AgentDefinition(**{_AGENT_FIELDS.get(field, field): value for field, value in agent.items()})


def _with_permissions(settings: Mapping[str, Any], permissions: Mapping[str, bool | list[str]]) -> Mapping[str, Any]:
    if not permissions:
        return settings
    held = settings.get("permissions", {})
    if not isinstance(held, dict):
        raise TypeError("settings.permissions is not an object")
    joined = dict(held)
    for name, value in permissions.items():
        if isinstance(value, list):
            listed = held.get(name, [])
            if not isinstance(listed, list):
                raise TypeError(f"settings.permissions.{name} is not a list")
            joined[name] = [*listed, *value]
        else:
            joined[name] = value
    return {**settings, "permissions": joined}
