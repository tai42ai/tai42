"""The engine of a ``claude_code`` session brought up, the engine and Claude Code real and its model scripted: at the
open where the session keeps it running, and in a fresh life after a version move; and the starts that fail the
session, each with its code and its whole message."""

from __future__ import annotations

import signal
from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import close, event, events, opened, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.scripted_engine.home_lock import engine_lives
from tai42_e2e_fixtures.scripted_engine.wire import protocol

from ._claude_support import (
    CLAUDE_CODE,
    ENGINE_SCRIPTS,
    EXEC_DEADLINE_SECONDS,
    EXEC_DEADLINE_SETTING,
    assert_engine_code_written,
    claude_code_arguments,
    claude_session,
    engine_home,
    play,
    sent_turn,
    session_processes,
    signal_engine_daemon,
    signed_in,
    stored_folder,
    turn_ended,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


def _option(arguments: list[str], flag: str) -> str:
    """The value Claude Code's ``arguments`` give ``flag``."""
    return arguments[arguments.index(flag) + 1]


async def _failed_open(stack: TaiStack, uniq: Callable[[str], str], signal_number: int) -> dict[str, str]:
    """Open a session that keeps its engine running, its engine's daemon sent ``signal_number`` before it listens,
    and assert the open ends ``failed`` with no compute and no engine left; the failure's data."""
    api = await signed_in(stack, uniq)
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = str((await api.post("/api/sessions", json={"agent": agent}))["id"])
    signal_engine_daemon(stack, session_id, signal_number)
    failed = await event(api, session_id, "session.failed")
    await state(api, session_id, "failed", compute="none")
    assert not engine_lives(engine_home(stack, session_id))
    assert session_processes(stack, session_id) == []
    await close(api, session_id)
    return failed["data"]


@pytest.mark.needs("kind:storage")
async def test_a_session_that_keeps_its_engine_running_has_it_up_from_the_open_on_the_code_the_start_wrote(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    llm_stub.script([{"content": "done"}])
    api = await signed_in(stack, uniq)
    plugin = {"name": "notes", "source": await stored_folder(api, uniq, {"plugin.json": "{}"})}
    session_id = await claude_session(
        api, uniq, keep_running=True, kind_settings={"max_turns": 7}, kind_folders=[plugin]
    )
    home = engine_home(stack, session_id)
    assert engine_lives(home)
    assert_engine_code_written(home)
    assert (home / "plugins" / "notes" / "plugin.json").read_text(encoding="utf-8") == "{}"

    await turn_ended(api, session_id, await sent_turn(api, session_id, "hello"))
    arguments = claude_code_arguments(stack, session_id)
    assert _option(arguments, "--max-turns") == "7"
    assert _option(arguments, "--plugin-dir") == str(home / "plugins" / "notes")
    await close(api, session_id)


async def test_a_session_that_does_not_keep_its_engine_running_opens_with_none_up(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=False)
    assert not engine_lives(engine_home(stack, session_id))
    assert session_processes(stack, session_id) == []
    await close(api, session_id)


async def test_a_version_move_ends_the_engine_s_life_and_starts_another_on_the_new_version(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    llm_stub.script([{"content": "first"}, {"content": "second"}])
    api = await signed_in(stack, uniq)
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True, kind_settings={"max_turns": 7})
    session_id = await opened(api, agent)
    await turn_ended(api, session_id, await sent_turn(api, session_id, "hello"))
    first = _option(claude_code_arguments(stack, session_id), "--max-turns")
    moved = {
        "kind": CLAUDE_CODE,
        "instructions": "Answer in two lines.",
        "keep_running": True,
        "kind_settings": {"max_turns": 8},
    }
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    await turn_ended(api, session_id, await sent_turn(api, session_id, "hello again"))

    assert [first, _option(claude_code_arguments(stack, session_id), "--max-turns")] == ["7", "8"]
    lives = [
        str(frame["frame_id"]).rpartition("/")[0]
        for frame in await events(api, session_id)
        if frame["event"] == "message.final"
    ]
    assert len(lives) == len(set(lives)) == 2
    assert engine_lives(engine_home(stack, session_id))
    await close(api, session_id)


async def test_a_daemon_that_ends_before_it_listens_fails_the_session_at_once(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    assert await _failed_open(claude_agent_stack, uniq, signal.SIGKILL) == {
        "code": "engine_start_failed",
        "message": "the engine's daemon ended before it listened",
    }


async def test_an_engine_on_another_sdk_than_the_pin_fails_the_session_naming_both(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = await signed_in(claude_agent_stack, uniq)
    play(claude_agent_stack, ENGINE_SCRIPTS / "runs_another_sdk.py")
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = str((await api.post("/api/sessions", json={"agent": agent}))["id"])
    failed = await event(api, session_id, "session.failed")
    await state(api, session_id, "failed", compute="none")
    assert not engine_lives(engine_home(claude_agent_stack, session_id))
    await close(api, session_id)
    assert failed["data"] == {
        "code": "engine_version_mismatch",
        "message": (
            "the engine's claude-agent-sdk 0.0.1 is not the kind's pin "
            f"{protocol.CLAUDE_AGENT_SDK_VERSION}: install the pin in the image"
        ),
    }


@pytest.mark.needs("process:restart", "mutable")
async def test_a_start_past_its_deadline_fails_the_session_and_its_daemon_ends_with_the_compute(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    with deployment_settings(claude_agent_stack, {EXEC_DEADLINE_SETTING: str(EXEC_DEADLINE_SECONDS)}):
        assert await _failed_open(claude_agent_stack, uniq, signal.SIGSTOP) == {
            "code": "engine_start_failed",
            "message": f"the engine's start did not end within {EXEC_DEADLINE_SECONDS} seconds",
        }
