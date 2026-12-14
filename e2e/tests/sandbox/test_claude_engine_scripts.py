"""Each script the ``claude_code`` set has its engine play, started as the fake sandbox starts it: what its start
answers and what its engine does."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from tai42_e2e_fixtures.scripted_engine.wire import error_codes, protocol

from ._engine_home import EngineHome, start_input

_SCRIPTS = Path(__file__).parents[1] / "agents_claude" / "engine_scripts"


async def _shutdown_errors(home: EngineHome) -> object:
    """The errors the engine answers a shutdown with, once its process has ended."""
    relay = await home.attach()
    await relay.send(protocol.ShutdownFrame(id="end"))
    result = await relay.read_a(protocol.ShutdownResultFrame)
    await home.wait_until_free()
    return result.errors


async def test_the_engine_that_stays_up_writes_each_start_and_removes_its_credentials_at_its_end(
    home: EngineHome,
) -> None:
    home.play_script(_SCRIPTS / "stays_up.py")
    for _ in range(2):
        assert await home.start() == (0, "")
        await home.wait_until_there("creds/ANTHROPIC_API_KEY")
        assert await _shutdown_errors(home) is protocol.ABSENT
        assert not (home.path / "creds").exists()
    first, second = [json.loads(line) for line in (home.path / "starts").read_text().splitlines()]
    assert first["options"] == second["options"] == {"model": "acme"}
    assert first["engine_id"] != second["engine_id"]


async def test_the_engine_that_dies_fails_its_start_at_once(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "dies_before_listening.py")
    code, stderr = await home.start()
    assert code != 0
    assert stderr.strip() == "the engine's daemon ended before it listened"
    assert home.is_free()


async def test_the_engine_that_never_listens_holds_its_start(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "never_listens.py")
    starting = await home.spawn("start")
    assert starting.stdin is not None
    starting.stdin.write(start_input())
    starting.stdin.write_eof()
    await home.wait_until_there("engine.lock")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(starting.wait(), timeout=1)
    assert not home.is_free()


async def test_the_engine_on_another_sdk_says_so(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "runs_another_sdk.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    assert relay.hello is not None
    assert relay.hello.sdk_version == "0.0.1"


async def test_the_engine_that_cannot_redact_fails_that_step_of_its_shutdown(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "cannot_redact.py")
    assert await home.start() == (0, "")
    assert await _shutdown_errors(home) == [
        protocol.FrameError(
            code=error_codes.ErrorCode.TRANSCRIPT_REDACTION_FAILED,
            message="PermissionError: not writable at /home/sandbox/.claude/projects/kept.jsonl",
        )
    ]
