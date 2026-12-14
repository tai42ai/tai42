"""The engine of a ``claude_code`` session brought up: at the open where the session keeps it running, and in a fresh
life after a version move; and the starts that fail the session, each with its code and its whole message."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import close, event, opened, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.scripted_engine.home_lock import engine_lives
from tai42_e2e_fixtures.scripted_engine.wire import protocol

from ._claude_support import (
    CLAUDE_CODE,
    ENGINE_SCRIPTS,
    EXEC_DEADLINE_SECONDS,
    EXEC_DEADLINE_SETTING,
    SANDBOX_HOME,
    assert_engine_code_written,
    claude_session,
    engine_home,
    play,
    signed_in,
    starts,
    stored_folder,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


async def _failed_open(stack: TaiStack, uniq: Callable[[str], str], script: str) -> dict[str, str]:
    """Open a session that keeps its engine running, the engine playing ``script``, and assert the open ends
    ``failed`` with no compute and no engine left; the failure's data."""
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / script)
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = str((await api.post("/api/sessions", json={"agent": agent}))["id"])
    failed = await event(api, session_id, "session.failed")
    await state(api, session_id, "failed", compute="none")
    assert not engine_lives(engine_home(stack, session_id))
    await close(api, session_id)
    return failed["data"]


@pytest.mark.needs("kind:storage")
async def test_a_session_that_keeps_its_engine_running_has_it_up_from_the_open_on_the_code_the_start_wrote(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / "stays_up.py")
    plugin = {"name": "notes", "source": await stored_folder(api, uniq, {"plugin.json": "{}"})}
    session_id = await claude_session(
        api, uniq, keep_running=True, kind_settings={"max_turns": 7}, kind_folders=[plugin]
    )
    home = engine_home(stack, session_id)
    assert engine_lives(home)
    assert_engine_code_written(home)
    (start,) = await starts(home, 1)
    assert start["options"]["max_turns"] == 7
    assert start["options"]["plugins"] == [{"type": "local", "path": f"{SANDBOX_HOME}/.tai42/plugins/notes"}]
    assert (home / "plugins" / "notes" / "plugin.json").read_text(encoding="utf-8") == "{}"
    await close(api, session_id)


async def test_a_session_that_does_not_keep_its_engine_running_opens_with_none_up(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / "stays_up.py")
    session_id = await claude_session(api, uniq, keep_running=False)
    home = engine_home(stack, session_id)
    assert not engine_lives(home)
    assert not (home / "starts").exists()
    await close(api, session_id)


async def test_a_version_move_ends_the_engine_s_life_and_starts_another_on_the_new_version(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / "stays_up.py")
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True, kind_settings={"max_turns": 7})
    session_id = await opened(api, agent)
    moved = {
        "kind": CLAUDE_CODE,
        "instructions": "Answer in two lines.",
        "keep_running": True,
        "kind_settings": {"max_turns": 8},
    }
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    home = engine_home(stack, session_id)
    first, second = await starts(home, 2)
    assert first["engine_id"] != second["engine_id"]
    assert [start["options"]["max_turns"] for start in (first, second)] == [7, 8]
    assert engine_lives(home)
    await close(api, session_id)


async def test_a_daemon_that_ends_before_it_listens_fails_the_session_at_once(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    assert await _failed_open(claude_agent_stack, uniq, "dies_before_listening.py") == {
        "code": "engine_start_failed",
        "message": "the engine's daemon ended before it listened",
    }


async def test_an_engine_on_another_sdk_than_the_pin_fails_the_session_naming_both(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    assert await _failed_open(claude_agent_stack, uniq, "runs_another_sdk.py") == {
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
        assert await _failed_open(claude_agent_stack, uniq, "never_listens.py") == {
            "code": "engine_start_failed",
            "message": f"the engine's start did not end within {EXEC_DEADLINE_SECONDS} seconds",
        }
