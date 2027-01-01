"""What Claude Code is started with under each provider and gateway way: the files and the frame the kind places,
read by the engine, and the connect that follows."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions

from tai42_agents.claude_code.engine.codec import frame_bytes, read_down_frame
from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE
from tai42_agents.claude_code.engine.credentials import CREDENTIALS_DIRECTORY
from tai42_agents.claude_code.engine.protocol import PROTOCOL_VERSION, CredentialsFrame, TurnDoneFrame
from tai42_agents.claude_code.settings import claude_code_settings

from . import _claude_sdk_frames as frames
from ._claude_sdk_fake import Connected
from ._claude_turn_engine import turn_frame
from ._credential_placing import Hold, run
from ._credential_ways import KEYLESS_FOUNDRY_GATEWAY, WAYS, connection
from ._engine_life import an_attached_life
from ._session_home import enter_session_home

#: Anthropic's own ways, left out here: each way's files are proven placed apart, and the connect reads its variables
#: from the placed files by one path for every way, which the other ways prove.
_MODEL_WAYS = frozenset({"api_key", "auth_token", "setup_token", "login"})
#: Each provider and gateway way: the fields of its credential, and the files the kind places for them.
_STARTED: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    **{way: (fields, files) for way, (fields, files, _) in WAYS.items() if way not in _MODEL_WAYS},
    "foundry_gateway with no key": KEYLESS_FOUNDRY_GATEWAY,
}
_FIXED_ENVIRONMENT = {
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "DISABLE_AUTOUPDATER": "1",
    "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1",
    "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
}


pytestmark = pytest.mark.usefixtures("claude_deployment", "_session")


@pytest.fixture
def _session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    enter_session_home(tmp_path, monkeypatch)
    monkeypatch.setenv(WORKSPACE_VARIABLE, str(tmp_path))
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_MODEL", "a-model")
    claude_code_settings.cache_clear()


def _placed_by_the_kind(way: str, fields: Mapping[str, str]) -> tuple[dict[str, str], dict[str, Any]]:
    """The files the kind writes for a connection of ``way``, and the frame it sends."""
    placed: list[tuple[dict[str, str], dict[str, Any]]] = []

    async def scenario(hold: Hold) -> None:
        placed.append(await hold.placed())

    run({"claude_code": connection(way, fields)}, scenario)
    return placed[0]


async def _read_by_the_engine(frame: Mapping[str, Any]) -> CredentialsFrame:
    stream = asyncio.StreamReader()
    stream.feed_data(frame_bytes(json.dumps({"v": PROTOCOL_VERSION, "id": "c-1", **frame}).encode()))
    stream.feed_eof()
    read = await read_down_frame(stream)
    assert isinstance(read, CredentialsFrame)
    return read


async def _started_with(placed: Mapping[str, Any]) -> tuple[CredentialsFrame, ClaudeAgentOptions]:
    """The frame as the engine reads it, and the options of the Claude Code its first turn connects."""
    frame = await _read_by_the_engine(placed)
    async with an_attached_life() as (life, holder):
        holder.send(frame)
        await holder.taken(frame.id)
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        options = (await life.claude.next(Connected)).options
        life.claude.play(frames.result(uuid))
        await holder.next(TurnDoneFrame)
    return frame, options


def _write_files(files: Mapping[str, str]) -> None:
    for name, value in files.items():
        path = Path(CREDENTIALS_DIRECTORY) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.encode())


@pytest.mark.parametrize("case", _STARTED)
def test_claude_code_is_started_with_its_way_s_variables_alone_and_the_options_composed(case: str) -> None:
    fields, files = _STARTED[case]
    way = case.split()[0]
    written, sent = _placed_by_the_kind(way, fields)
    assert written == files
    _write_files(written)

    frame, options = asyncio.run(_started_with(sent))

    variables = {name: value for name, value in files.items() if "/" not in name}
    assert options.env == {**variables, "HOME": str(Path.home()), **_FIXED_ENVIRONMENT}
    assert frame.options == sent["options"]
    assert frame.options["model"] == "a-model"
    assert {name: getattr(options, name) for name in frame.options} == frame.options
