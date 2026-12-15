"""What the real Claude Code legs share, whichever set holds one: the marks of a real leg and of one on the
Anthropic key, a session on a cheap model, how long a real turn is waited for, and the proof that the engine which
answered is the pinned release.
"""

from __future__ import annotations

import importlib.metadata
import os
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import opened, template
from tai42_e2e.settings import LLM_PROVIDERS, HarnessSettings
from tai42_e2e_fixtures.scripted_engine.wire import protocol

#: The kind's name, and its sign-in connector's id.
CLAUDE_CODE = "claude_code"

#: How long a real turn is waited for, its engine's start included.
REAL_TURN_DEADLINE = 180.0

#: The marks of a real leg. A leg's time holds its stack's boot and its turns.
REAL_LEG = [pytest.mark.claude_code_real, pytest.mark.timeout(600)]

#: Skips a leg that calls Anthropic where the run holds no Anthropic key.
NEEDS_ANTHROPIC_KEY = pytest.mark.skipif(
    not HarnessSettings().is_real("claude_agent"),
    reason="the Claude Code real legs need TAI_E2E_REAL=claude_agent and the platform's Anthropic API key",
)

#: The marks of a module whose legs call Anthropic.
ANTHROPIC_LEG = [*REAL_LEG, NEEDS_ANTHROPIC_KEY]


def anthropic_model() -> str:
    """The cheap Anthropic model of the harness: ``REAL_E2E_LLM_MODEL`` where set."""
    return os.environ.get("REAL_E2E_LLM_MODEL") or LLM_PROVIDERS["anthropic"].default_llm_model


async def anthropic_session(
    api: ApiClient, uniq: Callable[[str], str], *, kind_settings: dict[str, Any] | None = None, **fields: Any
) -> str:
    """An opened session of a fresh template of the kind, ``fields`` the template's; its id.

    It runs :func:`anthropic_model` unless ``kind_settings`` names a model."""
    settings = {"model": anthropic_model(), **(kind_settings or {})}
    return await opened(api, await template(api, uniq, kind=CLAUDE_CODE, kind_settings=settings, **fields))


def assert_the_pinned_engine_answered(logged: list[dict[str, Any]]) -> None:
    """Assert the engine of an answered session, whose log is ``logged``, is the release the kind is written against.

    The kind refuses any other at the engine's start with an ``error``, so a log that holds none is an engine at the
    pin; this environment's own install is compared with the pin itself."""
    errors = [frame["data"] for frame in logged if frame["event"] == "error"]
    assert errors == [], f"the session logged {errors}"
    installed = importlib.metadata.version("claude-agent-sdk")
    pin = protocol.CLAUDE_AGENT_SDK_VERSION
    assert installed == pin, f"this environment holds claude-agent-sdk {installed}, not the kind's pin {pin}"
