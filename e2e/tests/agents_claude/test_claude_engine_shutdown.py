"""The engine of a ``claude_code`` session brought down: at the close and at the sleep, whether one is up or a life
that ended left what it owes behind; the shutdown's failures, at the close told to the owner and at a sleep failing the
session, each with its whole text; and what a failed one leaves, paid by a later shutdown or the next start."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import (
    SESSIONS_CLOCK_IDLE_SECONDS,
    SESSIONS_FAST_WALK_SECONDS,
    SESSIONS_SHORT_LEASE_SECONDS,
)
from tai42_e2e.notifications_feed import messages_naming
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import close, event, event_names, file_put, opened, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.scripted_engine.home_lock import engine_lives
from tai42_e2e_fixtures.scripted_engine.left_on_home import (
    leave_credentials,
    leave_endless_placed_values,
    leave_irremovable_credentials,
    leave_placed_values,
    leave_unwritable_transcript,
)
from tai42_e2e_fixtures.scripted_engine.wire import credentials, placed_values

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
    wake,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: Sessions that sleep after a few idle seconds.
_SLEEPY = {
    "TAI_SESSIONS_IDLE_SHUTDOWN_SECONDS": str(SESSIONS_CLOCK_IDLE_SECONDS),
    "TAI_SESSIONS_LEASE_SECONDS": str(SESSIONS_SHORT_LEASE_SECONDS),
    "TAI_SESSIONS_REAP_INTERVAL_SECONDS": str(SESSIONS_FAST_WALK_SECONDS),
}

#: Every command the kind runs in a session bounded by a deadline a case waits out.
_SHORT_DEADLINE = {EXEC_DEADLINE_SETTING: str(EXEC_DEADLINE_SECONDS)}

_VALUES_STAY = "the engine's credential values stay on the session's home disk"
_VALUES_MAY_STAY = "the engine's credential values may stay on the session's home disk"
_TRANSCRIPT_MAY_HOLD = "its kept transcript may hold unredacted values"
_IRREMOVABLE = (
    f"credential files not removed: NotADirectoryError: [Errno 20] Not a directory: 'creds' at creds; {_VALUES_STAY}"
)
_TRANSCRIPT = f"{SANDBOX_HOME}/.claude/projects/kept.jsonl"
_UNWRITABLE_CAUSE = f"IsADirectoryError: [Errno 21] Is a directory: '{_TRANSCRIPT}.redacting' at {_TRANSCRIPT}"
_UNWRITABLE = f"transcript rewrite failed: {_UNWRITABLE_CAUSE}; {_TRANSCRIPT_MAY_HOLD}"


def _leave_unwritable_transcript_and_irremovable_credentials(home: Path) -> None:
    leave_unwritable_transcript(home)
    leave_irremovable_credentials(home)


@pytest.fixture
def sleepy_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack with sessions that sleep after a few idle seconds."""
    with deployment_settings(claude_agent_stack, _SLEEPY):
        yield claude_agent_stack


@pytest.fixture
def slow_engine_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack with sessions that sleep after a few idle seconds, the kind's commands on a short deadline and
    the kept transcript redacted."""
    with deployment_settings(
        claude_agent_stack, {**_SLEEPY, **_SHORT_DEADLINE, "TAI_MCP_SANDBOX_SCRUB_TRANSCRIPT": "true"}
    ):
        yield claude_agent_stack


async def _closed_with_failure(api: ApiClient, agent: str, session_id: str) -> str:
    """Close the session, assert it closed with its shutdown's failure told to its owner once; the failure."""
    await close(api, session_id)
    await state(api, session_id, "closed")
    cause = str((await event(api, session_id, "kind.shutdown_failed"))["data"]["cause"])
    assert (await event_names(api, session_id))[-2:] == ["kind.shutdown_failed", "session.closed"]
    assert await messages_naming(api, session_id) == [
        f"Your session {session_id} ({agent}) was closed; its engine's shutdown failed: {cause}."
    ]
    return cause


async def _session_left(
    stack: TaiStack, uniq: Callable[[str], str], leave: Callable[[Path], None]
) -> tuple[ApiClient, str, str, Path]:
    """A session with no engine up whose home holds what ``leave`` puts there: its person, agent, id and engine home."""
    api = await signed_in(stack, uniq)
    agent = await template(api, uniq, kind=CLAUDE_CODE)
    session_id = await opened(api, agent)
    home = engine_home(stack, session_id)
    home.mkdir(parents=True, exist_ok=True)
    leave(home)
    return api, agent, session_id, home


async def _failed_at_the_sleep(api: ApiClient, session_id: str, count: int) -> str:
    """The message of the session's ``count``-th failure, a shutdown's at a sleep, once its compute has ended."""
    failed = await event(api, session_id, "session.failed", count=count)
    assert failed["data"]["code"] == "shutdown_failed"
    await state(api, session_id, "failed", compute="none")
    return str(failed["data"]["message"])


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


@pytest.mark.parametrize(
    ("script", "cause"),
    [
        ("cannot_redact.py", _UNWRITABLE),
        ("cannot_remove_credentials.py", _IRREMOVABLE),
    ],
)
async def test_a_step_the_engine_fails_at_the_close_is_told_to_the_owner_and_the_session_closes(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], script: str, cause: str
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / script)
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = await opened(api, agent)
    assert await _closed_with_failure(api, agent, session_id) == cause


@pytest.mark.parametrize(
    ("leave", "cause"),
    [
        (leave_irremovable_credentials, _IRREMOVABLE),
        (_leave_unwritable_transcript_and_irremovable_credentials, f"{_UNWRITABLE}; and {_IRREMOVABLE}"),
    ],
)
async def test_a_step_settle_fails_at_a_close_with_no_engine_up_is_told_with_its_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], leave: Callable[[Path], None], cause: str
) -> None:
    api, agent, session_id, _ = await _session_left(claude_agent_stack, uniq, leave)
    assert await _closed_with_failure(api, agent, session_id) == cause


@pytest.mark.parametrize("owed", [True, False])
async def test_a_failed_write_of_the_engine_s_code_at_a_close_with_no_engine_up_says_what_the_home_may_hold(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], owed: bool
) -> None:
    def leave(home: Path) -> None:
        (home / "engine").write_text("in the way", encoding="utf-8")
        if owed:
            leave_credentials(home)
            leave_placed_values(home)

    api, agent, session_id, _ = await _session_left(claude_agent_stack, uniq, leave)
    cause = await _closed_with_failure(api, agent, session_id)
    code = f"{SANDBOX_HOME}/.tai42/engine"
    failed, *clauses = cause.split("; ")
    assert failed.startswith(f"sh -c 'mkdir -p {code} && tar -x -C {code}' failed ("), cause
    assert clauses == ([_VALUES_MAY_STAY, _TRANSCRIPT_MAY_HOLD] if owed else [])


@pytest.mark.needs("process:restart", "mutable")
@pytest.mark.parametrize("credentials_left", [True, False])
async def test_a_settle_past_its_deadline_at_the_close_says_what_the_home_may_hold(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], credentials_left: bool
) -> None:
    def leave(home: Path) -> None:
        leave_endless_placed_values(home)
        if credentials_left:
            leave_credentials(home)

    with deployment_settings(claude_agent_stack, _SHORT_DEADLINE):
        api, agent, session_id, _ = await _session_left(claude_agent_stack, uniq, leave)
        clauses = [_VALUES_MAY_STAY] if credentials_left else []
        assert await _closed_with_failure(api, agent, session_id) == "; ".join(
            [
                f"the engine's shutdown did not end within {EXEC_DEADLINE_SECONDS} seconds",
                *clauses,
                _TRANSCRIPT_MAY_HOLD,
            ]
        )


@pytest.mark.needs("process:restart", "mutable")
@pytest.mark.parametrize(
    ("script", "cause"),
    [
        (
            "never_ends.py",
            f"the engine did not exit within {EXEC_DEADLINE_SECONDS} seconds; it ends with the compute; "
            f"{_VALUES_MAY_STAY}; {_TRANSCRIPT_MAY_HOLD}",
        ),
        (
            "answers_and_never_ends.py",
            f"credential files not removed: PermissionError: not permitted at creds/acme; {_VALUES_STAY}; and the "
            f"engine did not exit within {EXEC_DEADLINE_SECONDS} seconds; it ends with the compute",
        ),
    ],
)
async def test_an_engine_that_does_not_exit_at_the_close_is_told_with_the_deadline_s_text(
    slow_engine_stack: TaiStack, uniq: Callable[[str], str], script: str, cause: str
) -> None:
    stack = slow_engine_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / script)
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = await opened(api, agent)
    home = engine_home(stack, session_id)
    assert await _closed_with_failure(api, agent, session_id) == cause
    assert not engine_lives(home)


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
    assert not (home / credentials.CREDENTIALS_DIRECTORY).exists()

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
    leave_credentials(home)
    await file_put(api, session_id, "notes.txt", b"awake")
    await event(api, session_id, "session.asleep", count=2)
    assert_engine_code_written(home)
    assert not (home / credentials.CREDENTIALS_DIRECTORY).exists()
    assert "kind.shutdown_failed" not in await event_names(api, session_id)
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_redaction_that_fails_at_a_sleep_fails_the_session_until_a_later_shutdown_pays_it(
    sleepy_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = await signed_in(sleepy_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=False)
    home = engine_home(sleepy_stack, session_id)
    await event(api, session_id, "session.asleep")
    transcript, in_the_way = leave_unwritable_transcript(home)

    for count in (1, 2):
        await file_put(api, session_id, "notes.txt", b"awake")
        assert await _failed_at_the_sleep(api, session_id, count) == _UNWRITABLE
    in_the_way.rmdir()
    await file_put(api, session_id, "notes.txt", b"awake")
    await event(api, session_id, "session.asleep", count=2)
    assert not (home / placed_values.PLACED_VALUES_FILE).exists()
    assert transcript.read_text(encoding="utf-8") == "[REDACTED]"
    assert "kind.shutdown_failed" not in await event_names(api, session_id)
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_life_that_ends_without_its_shutdown_is_redacted_by_the_next_start_or_refuses_it(
    slow_engine_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = slow_engine_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / "never_ends.py")
    session_id = await claude_session(api, uniq, keep_running=True)
    home = engine_home(stack, session_id)
    assert await _failed_at_the_sleep(api, session_id, 1) == (
        f"the engine did not exit within {EXEC_DEADLINE_SECONDS} seconds; it ends with the compute; "
        f"{_VALUES_MAY_STAY}; {_TRANSCRIPT_MAY_HOLD}"
    )
    record = home / placed_values.PLACED_VALUES_FILE
    assert (engine_lives(home), record.exists()) == (False, True)

    transcript, in_the_way = leave_unwritable_transcript(home)
    play(stack, ENGINE_SCRIPTS / "stays_up.py")
    await wake(api, session_id)
    refused = await event(api, session_id, "session.failed", count=2)
    assert refused["data"] == {
        "code": "engine_start_failed",
        "message": (
            f"the engine cannot start until the kept transcript is redacted: {_UNWRITABLE_CAUSE}; "
            "closing the session removes its disks"
        ),
    }
    await state(api, session_id, "failed", compute="none")
    assert record.exists()

    in_the_way.rmdir()
    await file_put(api, session_id, "notes.txt", b"awake")

    async def redacted() -> bool:
        return not record.exists()

    await wait_for_async(redacted, deadline=30, message=f"{record} was never removed")
    assert transcript.read_text(encoding="utf-8") == "[REDACTED]"
    await event(api, session_id, "session.asleep")
    assert not (home / credentials.CREDENTIALS_DIRECTORY).exists()
    assert (await event_names(api, session_id)).count("session.failed") == 2
    await close(api, session_id)
