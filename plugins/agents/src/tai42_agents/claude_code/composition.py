"""The Agent SDK options a session's engine runs on, composed from its template and the deployment's settings."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from importlib.metadata import version
from typing import Any

from tai42_contract.sessions import StoredFolder
from tai42_kit.utils.data.json_schema_util import to_portable_schema

from tai42_agents.claude_code.declaration import plugin_directory
from tai42_agents.claude_code.settings import deployment_settings
from tai42_agents.claude_code.template import ClaudeCodeKindSettings

_CLIENT_APP = f"tai42-agents/{version('tai42-agents')}"


def _overlaid(under: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """``under`` with ``over`` on it: objects both hold are joined key by key, any other value is ``over``'s."""
    joined = dict(under)
    for key, value in over.items():
        held = joined.get(key)
        joined[key] = _overlaid(held, value) if isinstance(held, Mapping) and isinstance(value, Mapping) else value
    return joined


def _is_said(value: Any) -> bool:
    return value is not None and value not in ("", [], {})


def compose_options(said: ClaudeCodeKindSettings, kind_folders: Sequence[StoredFolder], *, home: str) -> dict[str, Any]:
    """The options a template and the deployment decide, as JSON, each under its ``ClaudeAgentOptions`` name.

    ``said`` is the template's stored settings, ``kind_folders`` its plugins and ``home`` the session's home.

    ``agents`` and ``settings`` are objects the engine's side turns into the SDK's own forms. An option neither
    the template nor the deployment says is left out. Of the options the platform fixes, ``client_app`` is here, since
    it holds this package's version; the others are the engine's side's to add.
    """
    written = said.model_dump(by_alias=True, exclude_none=True)
    deployment = deployment_settings()
    output_format = said.output_format
    options = {
        "model": said.model or deployment.model,
        "fallback_model": said.fallback_model,
        "effort": said.effort,
        "thinking": written.get("thinking"),
        "max_turns": said.max_turns or deployment.max_turns,
        "max_budget_usd": said.max_budget_usd or deployment.max_budget_usd,
        "permission_mode": said.permission_mode,
        "tools": written.get("engine_tools"),
        "disallowed_tools": said.engine_disallowed_tools,
        "agents": written.get("agents"),
        "mcp_servers": written.get("mcp_servers"),
        "settings": _overlaid(said.settings or {}, deployment.settings or {}),
        "plugins": [{"type": "local", "path": plugin_directory(home, folder.name)} for folder in kind_folders],
        "output_format": output_format
        and {"type": output_format.type, "schema": to_portable_schema(output_format.json_schema)},
        "betas": said.betas,
        "task_budget": written.get("task_budget"),
        "enable_file_checkpointing": said.file_checkpointing.enabled,
        "max_buffer_size": deployment.sdk_buffer_bytes,
        "client_app": _CLIENT_APP,
    }
    return {name: value for name, value in options.items() if _is_said(value)}


__all__ = ["compose_options"]
