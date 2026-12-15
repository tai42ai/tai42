"""What the real Claude Code legs share, proven with no engine and no credential: the skip outside their own step, the
model a session runs on, and the check of the engine's release."""

from __future__ import annotations

import importlib.metadata
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import real_claude_code
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.settings import HarnessSettings

pytestmark = pytest.mark.needs("no-stack")


def test_a_leg_is_marked_and_skips_naming_what_it_needs() -> None:
    marks = {mark.name: mark for mark in real_claude_code.ANTHROPIC_LEG}
    assert set(marks) == {"claude_code_real", "timeout", "skipif"}
    assert marks["skipif"].args == (not HarnessSettings().is_real("claude_agent"),)
    assert marks["skipif"].kwargs == {
        "reason": "the Claude Code real legs need TAI_E2E_REAL=claude_agent and the platform's Anthropic API key"
    }


@pytest.mark.parametrize(
    ("selected", "configured", "kind_settings", "expected"),
    [
        (None, None, None, {"model": "claude-haiku-4-5-20251001"}),
        ("anthropic", "", {"max_turns": 2}, {"model": "claude-haiku-4-5-20251001", "max_turns": 2}),
        ("anthropic", "a-model", None, {"model": "a-model"}),
        ("anthropic", "a-model", {"model": "another"}, {"model": "another"}),
        (None, "gpt-4o-mini", None, {"model": "claude-haiku-4-5-20251001"}),
        ("openai", "gpt-4o-mini", None, {"model": "claude-haiku-4-5-20251001"}),
    ],
)
async def test_a_session_runs_the_cheap_model_unless_one_of_anthropic_is_named(
    monkeypatch: pytest.MonkeyPatch,
    uniq: Callable[[str], str],
    selected: str | None,
    configured: str | None,
    kind_settings: dict[str, Any] | None,
    expected: dict[str, Any],
) -> None:
    for variable, value in (("REAL_E2E_LLM_PROVIDER", selected), ("REAL_E2E_LLM_MODEL", configured)):
        if value is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, value)
    asked: dict[str, Any] = {}

    async def template(api: ApiClient, uniq: Callable[[str], str], **fields: Any) -> str:
        asked.update(fields)
        return "assistant"

    async def opened(api: ApiClient, agent: str) -> str:
        return f"session of {agent}"

    monkeypatch.setattr(real_claude_code, "template", template)
    monkeypatch.setattr(real_claude_code, "opened", opened)
    api = ApiClient("http://127.0.0.1:9")
    session_id = await real_claude_code.anthropic_session(api, uniq, kind_settings=kind_settings, tools=["docs_*"])
    assert session_id == "session of assistant"
    assert asked == {"kind": "claude_code", "kind_settings": expected, "tools": ["docs_*"]}


def test_this_environment_holds_the_release_the_kind_is_written_against() -> None:
    real_claude_code.assert_the_pinned_engine_answered([{"event": "message.final", "data": {"text": "pong"}}])


def test_an_error_on_the_log_is_no_pinned_engine() -> None:
    refused = {"event": "error", "data": {"code": "engine_version_mismatch", "message": "not the pin"}}
    with pytest.raises(AssertionError) as raised:
        real_claude_code.assert_the_pinned_engine_answered([refused])
    assert str(raised.value) == f"the session logged {[refused['data']]}"


def test_another_release_in_this_environment_is_no_pinned_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.0.1")
    with pytest.raises(AssertionError) as raised:
        real_claude_code.assert_the_pinned_engine_answered([])
    assert str(raised.value) == "this environment holds claude-agent-sdk 0.0.1, not the kind's pin 0.2.187"
