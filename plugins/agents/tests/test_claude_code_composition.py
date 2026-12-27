"""The engine options composed from a ``claude_code`` template and the deployment's settings."""

from __future__ import annotations

import json
from importlib.metadata import version
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.errors import UnavailableError
from tai42_contract.sessions import AgentTemplate, StoredFolder

from tai42_agents.claude_code import compose_options, template
from tai42_agents.claude_code.settings import claude_code_settings

pytestmark = pytest.mark.usefixtures("claude_deployment")

_CLIENT_APP = f"tai42-agents/{version('tai42-agents')}"


def _options(kind_settings: dict[str, Any] | None = None, *folders: str) -> dict[str, Any]:
    stored = AgentTemplate(
        name="reviewer",
        version=1,
        kind="claude_code",
        instructions="Review.",
        kind_settings=kind_settings or {},
        kind_folders=[StoredFolder(name=name, source=f"plugins/{name}") for name in folders],
    )
    return compose_options(
        template.ClaudeCodeKindSettings.of_stored(stored.kind_settings), stored.kind_folders, home="/session/home"
    )


def test_a_template_that_says_nothing_on_a_deployment_that_says_nothing():
    assert _options() == {
        "max_turns": 100,
        "permission_mode": "default",
        "enable_file_checkpointing": False,
        "max_buffer_size": 16777216,
        "client_app": _CLIENT_APP,
    }


def test_every_option_a_template_says():
    agent = {
        "description": "Reviews a change.",
        "prompt": "Review it.",
        "disallowed_tools": ["Bash"],
        "mcpServers": ["docs"],
        "max_turns": 3,
        "permission_mode": "plan",
    }
    servers = {"docs": {"type": "http", "url": "https://mcp.example"}, "files": {"type": "stdio", "command": "serve"}}
    options = _options(
        {
            "model": "a-model",
            "fallback_model": "another-model",
            "effort": "high",
            "thinking": {"type": "enabled", "budget_tokens": 2048, "display": "summarized"},
            "max_turns": 7,
            "max_budget_usd": 1.5,
            "permission_mode": "acceptEdits",
            "engine_tools": ["Read"],
            "engine_disallowed_tools": ["WebFetch"],
            "agents": {"reviewer": agent},
            "mcp_servers": servers,
            "settings": {"permissions": {"deny": ["Bash(rm:*)"]}, "statusLine": None},
            "slash_commands": {"review": "Review the change."},
            "output_format": {"type": "json_schema", "schema": {"type": ["object", "null"]}},
            "betas": ["context-1m-2025-08-07"],
            "task_budget": {"total": 5000},
            "file_checkpointing": {"enabled": True},
            "remote_control": {"enabled": True},
        },
        "linter",
        "my plugin",
    )
    assert options == {
        "model": "a-model",
        "fallback_model": "another-model",
        "effort": "high",
        "thinking": {"type": "enabled", "budget_tokens": 2048, "display": "summarized"},
        "max_turns": 7,
        "max_budget_usd": 1.5,
        "permission_mode": "acceptEdits",
        "tools": ["Read"],
        "disallowed_tools": ["WebFetch"],
        "agents": {"reviewer": agent},
        "mcp_servers": servers,
        "settings": {"permissions": {"deny": ["Bash(rm:*)"]}, "statusLine": None},
        "plugins": [
            {"type": "local", "path": "/session/home/.tai42/plugins/linter"},
            {"type": "local", "path": "/session/home/.tai42/plugins/my plugin"},
        ],
        "output_format": {"type": "json_schema", "schema": {"anyOf": [{"type": "object"}, {"type": "null"}]}},
        "betas": ["context-1m-2025-08-07"],
        "task_budget": {"total": 5000},
        "enable_file_checkpointing": True,
        "max_buffer_size": 16777216,
        "client_app": _CLIENT_APP,
    }
    assert json.loads(json.dumps(options)) == options


def test_the_deployments_values_where_the_template_says_none(monkeypatch: pytest.MonkeyPatch):
    values = {"MODEL": "the-default", "MAX_TURNS": "9", "MAX_BUDGET_USD": "2.5", "SDK_BUFFER_BYTES": "4096"}
    for setting, value in values.items():
        monkeypatch.setenv(f"TAI_AGENTS_CLAUDE_{setting}", value)
    options = _options()
    assert (options["model"], options["max_turns"]) == ("the-default", 9)
    assert (options["max_budget_usd"], options["max_buffer_size"]) == (2.5, 4096)


def test_the_templates_values_over_the_deployments_defaults(monkeypatch: pytest.MonkeyPatch):
    for setting, value in {"MODEL": "the-default", "MAX_TURNS": "9", "MAX_BUDGET_USD": "2.5"}.items():
        monkeypatch.setenv(f"TAI_AGENTS_CLAUDE_{setting}", value)
    options = _options({"model": "a-model", "max_turns": 3, "max_budget_usd": 1})
    assert (options["model"], options["max_turns"], options["max_budget_usd"]) == ("a-model", 3, 1)


def test_a_field_left_empty_is_not_said(monkeypatch: pytest.MonkeyPatch):
    empty = {
        "model": "",
        "fallback_model": "",
        "engine_tools": [],
        "engine_disallowed_tools": [],
        "agents": {},
        "mcp_servers": {},
        "settings": {},
        "betas": [],
    }
    assert _options(empty) == _options()
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_MODEL", "the-default")
    claude_code_settings.cache_clear()
    assert _options(empty)["model"] == "the-default"


def test_all_of_claude_codes_tools_asked_for_by_name():
    preset = {"type": "preset", "preset": "claude_code"}
    assert _options({"engine_tools": preset})["tools"] == preset


def test_the_deployments_claude_code_settings_stand_over_the_templates(monkeypatch: pytest.MonkeyPatch):
    deployment = {
        "permissions": {"deny": ["WebFetch"]},
        "env": {"ANTHROPIC_BASE_URL": "https://gateway.example"},
        "hooks": {"Stop": [{"hooks": []}]},
        "language": "en",
    }
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_SETTINGS", json.dumps(deployment))
    said = {
        "permissions": {"deny": ["Bash"], "allow": ["Read"]},
        "env": {"ANTHROPIC_BASE_URL": "https://other.example", "LEVEL": "1"},
        "hooks": "none",
        "language": {"name": "fr"},
        "theme": "dark",
    }
    assert _options({"settings": said})["settings"] == {
        "permissions": {"deny": ["WebFetch"], "allow": ["Read"]},
        "env": {"ANTHROPIC_BASE_URL": "https://gateway.example", "LEVEL": "1"},
        "hooks": {"Stop": [{"hooks": []}]},
        "language": "en",
        "theme": "dark",
    }
    assert claude_code_settings().settings == deployment
    assert _options()["settings"] == deployment


def test_a_template_over_a_bound_lowered_since_its_save(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_MAX_TURNS", "5")
    with pytest.raises(ValidationError) as caught:
        _options({"max_turns": 7})
    assert [error["msg"] for error in caught.value.errors()] == [
        "kind_settings.max_turns 7 is above the deployment bound TAI_AGENTS_CLAUDE_MAX_TURNS (5)"
    ]


def test_the_output_schema_checked_at_the_save_is_not_checked_again(monkeypatch: pytest.MonkeyPatch):
    checked: list[dict[str, Any]] = []
    monkeypatch.setattr(template, "check_json_schema", checked.append)
    output_format = {"type": "json_schema", "schema": {"type": "object"}}
    template.ClaudeCodeKindSettings.model_validate({"output_format": output_format})
    assert checked == [{"type": "object"}]
    assert _options({"output_format": output_format})["output_format"] == output_format
    assert checked == [{"type": "object"}]


def test_deployment_settings_that_do_not_hold(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TAI_AGENTS_CLAUDE_BASE_IMAGE")
    with pytest.raises(UnavailableError, match=r"do not hold: TAI_AGENTS_CLAUDE_BASE_IMAGE: Field required$"):
        _options()
