"""The engine of a ``claude_code`` session brought down: at the close and at the sleep, whether one is up or a life
that ended left its credentials behind; and a shutdown that fails at the close, told to the owner."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from tai42_e2e.manifests.sessions import (
    SESSIONS_CLOCK_IDLE_SECONDS,
    SESSIONS_FAST_WALK_SECONDS,
    SESSIONS_SHORT_LEASE_SECONDS,
)
from tai42_e2e.notifications_feed import messages_naming
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import close, event, event_names, file_put, opened, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.scripted_engine.home_lock import engine_lives

from ._claude_support import (
    CLAUDE_CODE,
    ENGINE_SCRIPTS,
    assert_engine_code_written,
    claude_session,
    engine_home,
    play,
    signed_in,
    starts,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


@pytest.fixture
def sleepy_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack with sessions that sleep after a few idle seconds."""
    clock = {
        "TAI_SESSIONS_IDLE_SHUTDOWN_SECONDS": str(SESSIONS_CLOCK_IDLE_SECONDS),
        "TAI_SESSIONS_LEASE_SECONDS": str(SESSIONS_SHORT_LEASE_SECONDS),
        "TAI_SESSIONS_REAP_INTERVAL_SECONDS": str(SESSIONS_FAST_WALK_SECONDS),
    }
    with deployment_settings(claude_agent_stack, clock):
        yield claude_agent_stack


@pytest.mark.parametrize("keep_running", [True, False])
async def test_a_close_ends_cleanly_with_the_engine_up_and_with_none_up(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], keep_running: bool
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / "stays_up.py")
    session_id = await claude_session(api, uniq, keep_running=keep_running)
    assert engine_lives(engine_home(stack, session_id)) == keep_running
    await close(api, session_id)
    await state(api, session_id, "closed")
    names = await event_names(api, session_id)
    assert names[-1] == "session.closed"
    assert "kind.shutdown_failed" not in names
    assert await messages_naming(api, session_id) == []


async def test_a_redaction_that_fails_at_the_close_is_told_to_the_owner_and_the_session_closes(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / "cannot_redact.py")
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = await opened(api, agent)
    await close(api, session_id)
    await state(api, session_id, "closed")
    cause = (
        "transcript rewrite failed: PermissionError: not writable at /home/sandbox/.claude/projects/kept.jsonl; its "
        "kept transcript may hold unredacted values"
    )
    failed = await event(api, session_id, "kind.shutdown_failed")
    assert failed["data"] == {"cause": cause}
    assert (await event_names(api, session_id))[-2:] == ["kind.shutdown_failed", "session.closed"]
    assert await messages_naming(api, session_id) == [
        f"Your session {session_id} ({agent}) was closed; its engine's shutdown failed: {cause}."
    ]


@pytest.mark.needs("process:restart", "mutable")
async def test_a_sleep_ends_the_engine_with_its_credentials_and_a_files_act_wakes_it_in_a_new_life(
    sleepy_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = await signed_in(sleepy_stack, uniq)
    play(sleepy_stack, ENGINE_SCRIPTS / "stays_up.py")
    session_id = await claude_session(api, uniq, keep_running=True)
    home = engine_home(sleepy_stack, session_id)
    (first,) = await starts(home, 1)
    await event(api, session_id, "session.asleep")
    assert not engine_lives(home)
    assert not (home / "creds").exists()

    await file_put(api, session_id, "notes.txt", b"awake")
    await event(api, session_id, "session.woke")
    assert [start["engine_id"] == first["engine_id"] for start in await starts(home, 2)] == [True, False]
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_sleep_with_no_engine_up_removes_the_credentials_a_life_left_behind(
    sleepy_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = await signed_in(sleepy_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=False)
    home = engine_home(sleepy_stack, session_id)
    await event(api, session_id, "session.asleep")
    credentials = home / "creds"
    credentials.mkdir()
    (credentials / "ANTHROPIC_API_KEY").write_text("acme", encoding="utf-8")
    await file_put(api, session_id, "notes.txt", b"awake")
    await event(api, session_id, "session.asleep", count=2)
    assert_engine_code_written(home)
    assert not credentials.exists()
    assert "kind.shutdown_failed" not in await event_names(api, session_id)
    await close(api, session_id)
