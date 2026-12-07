"""``claude_code`` under ``MODEL_REPLAY_MODE``: its model calls never reach the platform's models, so
every door that would make one refuses a replay mode before any credential or sandbox work."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText
from tai42_kit.llm.replay import ModelReplayUnsupportedError
from tai42_kit.settings import reset_all_settings

import tai42_agents.claude_code.agent as agent_module
import tai42_agents.claude_code.workspace as workspace_module
from tai42_agents.claude_code.agent import ClaudeCodeAgent
from tai42_agents.claude_code.settings import ClaudeCodeSettings

from ._claude_app import build_local_app
from ._claude_stubs import MESSAGE, payload_for

_DIGEST = "registry.example/claude@sha256:" + "e" * 64
_MESSAGE = TemplatedText(content="hi")


@pytest.fixture(autouse=True)
def _claude_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    settings = ClaudeCodeSettings(session_image=_DIGEST, api_key=SecretStr("modelkey"))  # type: ignore[call-arg]
    monkeypatch.setattr(agent_module, "claude_code_settings", lambda: settings)
    monkeypatch.setattr(workspace_module, "runner_payload_files", payload_for(MESSAGE))
    yield
    monkeypatch.undo()
    reset_all_settings()


def _set_mode(monkeypatch: pytest.MonkeyPatch, mode: str, directory: Path) -> None:
    monkeypatch.setenv("MODEL_REPLAY_MODE", mode)
    monkeypatch.setenv("MODEL_REPLAY_DIR", str(directory))
    reset_all_settings()


async def _run(agent: ClaudeCodeAgent) -> Any:
    return await agent.run(user_message=_MESSAGE)


async def _astream(agent: ClaudeCodeAgent) -> Any:
    return [event async for event in agent.astream(user_message=_MESSAGE)]


async def _resume(agent: ClaudeCodeAgent) -> Any:
    return await agent.aresume_park(
        rebuild_kwargs={"options_snapshot": {"response_format": None}},
        thread_id="t",
        resume_map={"int-1": {"int-1": "yes"}},
    )


def _drive(door: Callable[[ClaudeCodeAgent], Awaitable[Any]]) -> Any:
    async def _bound() -> Any:
        with tai42_app.bound(build_local_app()):
            return await door(ClaudeCodeAgent())

    return asyncio.run(_bound())


@pytest.mark.parametrize("mode", ["record", "replay"])
@pytest.mark.parametrize("door", [_run, _astream, _resume])
def test_a_replay_mode_is_refused_before_credentials_are_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, door: Callable[[ClaudeCodeAgent], Awaitable[Any]]
) -> None:
    async def _no_credentials(_settings: ClaudeCodeSettings) -> Any:
        raise AssertionError("credentials were resolved")

    monkeypatch.setattr(agent_module, "resolve_creds", _no_credentials)
    _set_mode(monkeypatch, mode, tmp_path)

    with pytest.raises(ModelReplayUnsupportedError, match="run it with MODEL_REPLAY_MODE=off"):
        _drive(door)


def test_the_agent_runs_with_replay_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _set_mode(monkeypatch, "off", tmp_path)
    assert _drive(_run) == "hello world"
