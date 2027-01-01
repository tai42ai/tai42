"""The ``kind_settings`` a template of the ``claude_code`` kind is refused for, each with its whole text, and the
gateway address it is taken with."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.stack import TaiStack

from ._claude_support import CLAUDE_CODE, SCRIPTED_LEG

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code"),
    SCRIPTED_LEG,
]

_NEVER_REACH = "under it the engine's questions and plan approvals never reach a person"
_WAY_FIELD = "a field of the credential's way; the way carries it, never a setting"
_CONNECT_INSTEAD = "the provider is the credential's way; connect with one of these ways instead"


def _body(**kind_settings: Any) -> dict[str, Any]:
    return {"kind": CLAUDE_CODE, "instructions": "Answer in one line.", "kind_settings": kind_settings}


def _engine_env(name: str, value: str) -> dict[str, Any]:
    return {"settings": {"env": {name: value}}}


@pytest.mark.parametrize(
    ("kind_settings", "refusal"),
    [
        (
            {"permission_mode": "bypassPermissions"},
            f"kind_settings.permission_mode bypassPermissions is refused: {_NEVER_REACH}",
        ),
        ({"permission_mode": "dontAsk"}, f"kind_settings.permission_mode dontAsk is refused: {_NEVER_REACH}"),
        (
            {"permission_mode": "auto"},
            "kind_settings.permission_mode auto is refused: under it Claude Code's classifier decides tool calls in "
            "the person's place, and the engine's questions and plan approvals must reach a person",
        ),
        (
            {"mcp_servers": {"tai42": {"type": "http", "url": "https://tools.acme.test"}}},
            "kind_settings.mcp_servers: tai42 is the bridge server's name",
        ),
        ({"allowed_tools": ["Bash"]}, "kind_settings: unknown field allowed_tools"),
        (
            {"max_turns": 101},
            "kind_settings.max_turns 101 is above the deployment bound TAI_AGENTS_CLAUDE_MAX_TURNS (100)",
        ),
        (
            {"slash_commands": {"a b": "Tidy up."}},
            "kind_settings.slash_commands: a b is not a command name ([A-Za-z0-9_-]{1,64})",
        ),
        (
            _engine_env("ANTHROPIC_API_KEY", "acme"),
            "kind_settings.settings.env.ANTHROPIC_API_KEY: a variable that decides the model credential; "
            "a turn runs under one model credential",
        ),
        (
            _engine_env("ANTHROPIC_BEDROCK_BASE_URL", "https://gateway.acme.test"),
            f"kind_settings.settings.env.ANTHROPIC_BEDROCK_BASE_URL: {_WAY_FIELD}",
        ),
        (
            _engine_env("VERTEX_REGION_CLAUDE_5_OPUS", "global"),
            f"kind_settings.settings.env.VERTEX_REGION_CLAUDE_5_OPUS: {_WAY_FIELD}",
        ),
        (
            _engine_env("CLAUDE_CODE_USE_BEDROCK", "1"),
            f'kind_settings.settings.env.CLAUDE_CODE_USE_BEDROCK: {_CONNECT_INSTEAD}: "Amazon Bedrock API key", '
            '"Amazon Bedrock with AWS access keys", "Amazon Bedrock through a gateway"',
        ),
        (
            _engine_env("CLAUDE_CODE_SKIP_BEDROCK_AUTH", "1"),
            f"kind_settings.settings.env.CLAUDE_CODE_SKIP_BEDROCK_AUTH: {_CONNECT_INSTEAD}: "
            '"Amazon Bedrock through a gateway"',
        ),
        (
            _engine_env("AWS_PROFILE", "work"),
            "kind_settings.settings.env.AWS_PROFILE: a variable that decides the model credential; "
            "a turn runs under one model credential",
        ),
        (
            _engine_env("AWS_ENDPOINT_URL", "https://elsewhere.acme.test"),
            "kind_settings.settings.env.AWS_ENDPOINT_URL: a variable of the model's provider; the provider is the "
            "credential's way",
        ),
        (
            {"output_format": {"type": "json_schema", "schema": {"type": "string"}}},
            "kind_settings.output_format.schema: the root must have type object",
        ),
        (
            {"agents": {"reviewer": {"description": "Reviews.", "prompt": "Review it.", "model": ""}}},
            "kind_settings.agents.reviewer: model must name a model",
        ),
        (
            {"agents": {"reviewer": {"description": "Reviews.", "prompt": "Review it.", "max_turns": 0}}},
            "kind_settings.agents.reviewer: max_turns must be a positive integer",
        ),
        *(
            (
                {"settings": {command: "print-a-key"}},
                f"kind_settings.settings.{command}: {command} is a second model credential; a turn runs under one",
            )
            for command in ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh")
        ),
    ],
)
async def test_a_kind_setting_the_engine_could_not_run_under_is_refused_with_its_reason(
    claude_agent_stack: TaiStack, kind_settings: dict[str, Any], refusal: str
) -> None:
    answer = await claude_agent_stack.api().post("/api/agents/validate", json=_body(**kind_settings), expect=400)
    assert answer == {
        "error": f"kind_settings is not valid for kind {CLAUDE_CODE}: {refusal}",
        "field": "kind_settings",
    }


async def test_the_engine_s_own_address_setting_is_taken(claude_agent_stack: TaiStack) -> None:
    body = _body(**_engine_env("ANTHROPIC_BASE_URL", "https://gateway.acme.test"))
    assert await claude_agent_stack.api().post("/api/agents/validate", json=body) == {"valid": True}


async def test_a_refused_template_is_not_saved(claude_agent_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = claude_agent_stack.api()
    name = uniq("assistant").replace("_", "-")
    body = {**_body(permission_mode="auto"), "name": name}
    assert (await api.post("/api/agents", json=body, expect=400))["field"] == "kind_settings"
    await api.get(f"/api/agents/{name}", expect=404)
