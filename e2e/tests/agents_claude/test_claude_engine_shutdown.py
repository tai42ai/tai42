"""The engine of a ``claude_code`` session brought down, the engine and Claude Code real and its model scripted: at the
close and at the sleep, whether one is up or a life that ended left what it owes behind; the shutdown's failures, at
the close told to the owner and at a sleep failing the session, each with its whole text; and what a failed one
leaves, paid by a later shutdown or the next start."""

from __future__ import annotations

import contextlib
import signal
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from pathlib import Path

import pytest

from tai42_e2e.engine_code import credentials, placed_values
from tai42_e2e.engine_home_files import (
    engine_lives,
    leave_credentials,
    leave_endless_placed_values,
    leave_irremovable_credentials,
    leave_placed_values,
    leave_unwritable_transcript,
    left_transcript,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests.sessions import (
    SESSIONS_CLOCK_IDLE_SECONDS,
    SESSIONS_FAST_WALK_SECONDS,
    SESSIONS_SHORT_LEASE_SECONDS,
)
from tai42_e2e.notifications_feed import messages_naming
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.sandbox_profiles import set_default_idle_seconds
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_files import file_put
from tai42_e2e.session_log import event, event_names, events
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import account, close, opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for, wait_for_async

from ._claude_support import (
    CLAUDE_CODE,
    EXEC_DEADLINE_SECONDS,
    EXEC_DEADLINE_SETTING,
    RESTARTED_STACK_CASE_TIMEOUT,
    SCRIPTED_LEG,
    assert_engine_code_written,
    claude_session,
    connected,
    engine_home,
    model_held,
    sent_turn,
    signal_engine_daemon,
    turn_ended,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]

#: A walk that finds a session idle past its bound within seconds.
_FAST_WALK = {
    "TAI_SESSIONS_LEASE_SECONDS": str(SESSIONS_SHORT_LEASE_SECONDS),
    "TAI_SESSIONS_REAP_INTERVAL_SECONDS": str(SESSIONS_FAST_WALK_SECONDS),
}

#: Every command the kind runs in a session bounded by a deadline a case waits out.
_SHORT_DEADLINE = {EXEC_DEADLINE_SETTING: str(EXEC_DEADLINE_SECONDS)}
_SHORT_DEADLINE_AND_REDACTION = {**_SHORT_DEADLINE, "TAI_MCP_SANDBOX_SCRUB_TRANSCRIPT": "true"}

_VALUES_STAY = "the engine's credential values stay on the session's home disk"
_VALUES_MAY_STAY = "the engine's credential values may stay on the session's home disk"
_TRANSCRIPT_MAY_HOLD = "its kept transcript may hold unredacted values"
_IRREMOVABLE = (
    f"credential files not removed: NotADirectoryError: [Errno 20] Not a directory: 'creds' at creds; {_VALUES_STAY}"
)


def _unwritable_cause(home: Path) -> str:
    """Why the redaction of the transcript ``leave_unwritable_transcript`` leaves beside the engine's ``home`` fails."""
    transcript = left_transcript(home)
    return f"IsADirectoryError: [Errno 21] Is a directory: '{transcript}.redacting' at {transcript}"


def _unwritable(home: Path) -> str:
    """The failure of that redaction, as a shutdown tells it."""
    return f"transcript rewrite failed: {_unwritable_cause(home)}; {_TRANSCRIPT_MAY_HOLD}"


def _leave_unwritable_transcript_and_irremovable_credentials(home: Path) -> None:
    leave_unwritable_transcript(home)
    leave_irremovable_credentials(home)


@contextlib.asynccontextmanager
async def _sleepy(stack: TaiStack, settings: Mapping[str, str]) -> AsyncIterator[TaiStack]:
    """``stack`` under ``settings`` and the fast walk, a session opened meanwhile asleep after a few idle seconds."""
    with deployment_settings(stack, {**_FAST_WALK, **settings}):
        replaced = await set_default_idle_seconds(stack.api(), SESSIONS_CLOCK_IDLE_SECONDS)
        try:
            yield stack
        finally:
            await set_default_idle_seconds(stack.api(), replaced)


@pytest.fixture
async def sleepy_stack(claude_agent_stack: TaiStack) -> AsyncIterator[TaiStack]:
    """The set's stack with sessions that sleep after a few idle seconds."""
    async with _sleepy(claude_agent_stack, {}) as stack:
        yield stack


@pytest.fixture
def deadline_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack with the kind's commands on a short deadline and the kept transcript redacted."""
    with deployment_settings(claude_agent_stack, _SHORT_DEADLINE_AND_REDACTION):
        yield claude_agent_stack


@pytest.fixture
async def slow_engine_stack(claude_agent_stack: TaiStack) -> AsyncIterator[TaiStack]:
    """The set's stack with sessions that sleep after a few idle seconds, the kind's commands on a short deadline and
    the kept transcript redacted."""
    async with _sleepy(claude_agent_stack, _SHORT_DEADLINE_AND_REDACTION) as stack:
        yield stack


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


async def _signed_in_as_themselves(stack: TaiStack, uniq: Callable[[str], str]) -> ApiClient:
    """A person acting as themselves, so their feed holds what is told to the owner, holding their own connection of
    the kind's connector."""
    _, api = await account(stack, uniq)
    return await connected(api, uniq)


async def _engine_up_after_a_turn(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[ApiClient, str, str, Path]:
    """A session that keeps its engine running, the moment its one turn, which placed its credentials, has ended: its
    person, agent, id and engine home.

    Its record is read, not its log: a session that sleeps a few idle seconds after its turn does so within one read
    of the log.
    """
    api = await _signed_in_as_themselves(stack, uniq)
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = await opened(api, agent)
    await sent_turn(api, session_id, "hello")

    async def turn_over() -> bool:
        detail = await api.get(f"/api/sessions/{session_id}")
        return detail["state"] == "idle" and detail["last_turn_at"] is not None

    await wait_for_async(turn_over, deadline=SESSION_DEADLINE, message=f"session {session_id} never ended its turn")
    return api, agent, session_id, engine_home(stack, session_id)


async def _session_left(
    stack: TaiStack, uniq: Callable[[str], str], leave: Callable[[Path], None]
) -> tuple[ApiClient, str, str, Path]:
    """A session with no engine up whose home holds what ``leave`` puts there: its person, agent, id and engine home."""
    api = await _signed_in_as_themselves(stack, uniq)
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
    api = await _signed_in_as_themselves(stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=keep_running)
    assert engine_lives(engine_home(stack, session_id)) == keep_running
    await close(api, session_id)
    await state(api, session_id, "closed")
    names = await event_names(api, session_id)
    assert names[-1] == "session.closed"
    assert "kind.shutdown_failed" not in names
    assert await messages_naming(api, session_id) == []


@pytest.mark.parametrize("unwritable", [True, False])
async def test_a_step_the_engine_fails_at_the_close_is_told_to_the_owner_and_the_session_closes(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], unwritable: bool
) -> None:
    stack = claude_agent_stack
    api = await _signed_in_as_themselves(stack, uniq)
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = await opened(api, agent)
    home = engine_home(stack, session_id)
    assert engine_lives(home)
    if unwritable:
        leave_unwritable_transcript(home)
    else:
        leave_irremovable_credentials(home)
    cause = _unwritable(home) if unwritable else _IRREMOVABLE
    assert await _closed_with_failure(api, agent, session_id) == cause


@pytest.mark.parametrize("unwritable", [False, True])
async def test_a_step_settle_fails_at_a_close_with_no_engine_up_is_told_with_its_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], unwritable: bool
) -> None:
    leave = _leave_unwritable_transcript_and_irremovable_credentials if unwritable else leave_irremovable_credentials
    api, agent, session_id, home = await _session_left(claude_agent_stack, uniq, leave)
    cause = f"{_unwritable(home)}; and {_IRREMOVABLE}" if unwritable else _IRREMOVABLE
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

    api, agent, session_id, home = await _session_left(claude_agent_stack, uniq, leave)
    cause = await _closed_with_failure(api, agent, session_id)
    code = f"{home}/engine"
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


@pytest.mark.timeout(RESTARTED_STACK_CASE_TIMEOUT)
@pytest.mark.needs("process:restart", "mutable")
async def test_an_engine_that_does_not_answer_its_shutdown_at_the_close_is_told_with_the_deadline_s_text(
    deadline_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = deadline_stack
    api = await _signed_in_as_themselves(stack, uniq)
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = await opened(api, agent)
    home = engine_home(stack, session_id)
    signal_engine_daemon(stack, session_id, signal.SIGSTOP)
    assert await _closed_with_failure(api, agent, session_id) == (
        f"the engine did not exit within {EXEC_DEADLINE_SECONDS} seconds; it ends with the compute; "
        f"{_VALUES_MAY_STAY}; {_TRANSCRIPT_MAY_HOLD}"
    )
    assert not engine_lives(home)


@pytest.mark.timeout(RESTARTED_STACK_CASE_TIMEOUT)
@pytest.mark.needs("process:restart", "mutable")
async def test_a_sleep_ends_the_engine_with_its_credentials_and_a_files_act_wakes_it_in_a_new_life(
    sleepy_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "asleep next"}, {"content": "awake again"}])
    llm_stub.hold()
    api = await _signed_in_as_themselves(sleepy_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=True)
    home = engine_home(sleepy_stack, session_id)
    first = await sent_turn(api, session_id, "hello")

    # A session whose turn runs does not sleep: its model call held, the turn has placed its credentials.
    await model_held(llm_stub)
    assert (engine_lives(home), (home / credentials.CREDENTIALS_DIRECTORY).exists()) == (True, True)
    slept = (await event_names(api, session_id)).count("session.asleep")
    llm_stub.release()
    await event(api, session_id, "session.asleep", count=slept + 1)
    assert not engine_lives(home)
    assert not (home / credentials.CREDENTIALS_DIRECTORY).exists()

    await file_put(api, session_id, "notes.txt", b"awake")
    # The woken engine is slept again after the stack's few idle seconds, sooner than a read of the log returns.
    wait_for(lambda: engine_lives(home), deadline=SESSION_DEADLINE, message=f"no engine started on {home} at the wake")
    await event(api, session_id, "session.woke")
    # The input may find the session slept again, then held until the wake it asks for: its turn is the next.
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello again"})
    await turn_ended(api, session_id, first + 1)
    lives = [
        str(frame["frame_id"]).rpartition("/")[0]
        for frame in await events(api, session_id)
        if frame["event"] == "message.final"
    ]
    assert len(lives) == len(set(lives)) == 2
    await close(api, session_id)


@pytest.mark.timeout(RESTARTED_STACK_CASE_TIMEOUT)
@pytest.mark.needs("process:restart", "mutable")
async def test_a_sleep_with_no_engine_up_removes_the_credentials_a_life_left_behind(
    sleepy_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = await _signed_in_as_themselves(sleepy_stack, uniq)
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


@pytest.mark.timeout(RESTARTED_STACK_CASE_TIMEOUT)
@pytest.mark.needs("process:restart", "mutable")
async def test_a_redaction_that_fails_at_a_sleep_fails_the_session_until_a_later_shutdown_pays_it(
    sleepy_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = await _signed_in_as_themselves(sleepy_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=False)
    home = engine_home(sleepy_stack, session_id)
    await event(api, session_id, "session.asleep")
    transcript, in_the_way = leave_unwritable_transcript(home)

    for count in (1, 2):
        await file_put(api, session_id, "notes.txt", b"awake")
        assert await _failed_at_the_sleep(api, session_id, count) == _unwritable(home)
    in_the_way.rmdir()
    await file_put(api, session_id, "notes.txt", b"awake")
    await event(api, session_id, "session.asleep", count=2)
    assert not (home / placed_values.PLACED_VALUES_FILE).exists()
    assert transcript.read_text(encoding="utf-8") == "[REDACTED]"
    assert "kind.shutdown_failed" not in await event_names(api, session_id)
    await close(api, session_id)


@pytest.mark.timeout(RESTARTED_STACK_CASE_TIMEOUT)
@pytest.mark.needs("process:restart", "mutable")
async def test_a_life_that_ends_without_its_shutdown_is_redacted_by_the_next_start_or_refuses_it(
    slow_engine_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = slow_engine_stack
    llm_stub.script([{"content": "done"}, {"content": "awake again"}])
    api, _, session_id, home = await _engine_up_after_a_turn(stack, uniq)
    signal_engine_daemon(stack, session_id, signal.SIGSTOP)
    assert await _failed_at_the_sleep(api, session_id, 1) == (
        f"the engine did not exit within {EXEC_DEADLINE_SECONDS} seconds; it ends with the compute; "
        f"{_VALUES_MAY_STAY}; {_TRANSCRIPT_MAY_HOLD}"
    )
    record = home / placed_values.PLACED_VALUES_FILE
    assert (engine_lives(home), record.exists()) == (False, True)

    transcript, in_the_way = leave_unwritable_transcript(home)
    # A failed session's engine starts at its next turn; the input is dropped where the start fails.
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello again"})
    refused = await event(api, session_id, "session.failed", count=2)
    assert refused["data"] == {
        "code": "engine_start_failed",
        "message": (
            f"the engine cannot start until the kept transcript is redacted: {_unwritable_cause(home)}; "
            "closing the session removes its disks"
        ),
    }
    await state(api, session_id, "failed", compute="none")
    assert record.exists()

    in_the_way.rmdir()
    llm_stub.hold()
    turn = await sent_turn(api, session_id, "hello once more")
    # A session whose turn runs does not sleep: its model call held, the start alone has redacted.
    await model_held(llm_stub)
    assert transcript.read_text(encoding="utf-8") == "[REDACTED]"
    slept = (await event_names(api, session_id)).count("session.asleep")
    llm_stub.release()
    await turn_ended(api, session_id, turn)
    await event(api, session_id, "session.asleep", count=slept + 1)
    assert not record.exists()
    assert not (home / credentials.CREDENTIALS_DIRECTORY).exists()
    assert (await event_names(api, session_id)).count("session.failed") == 2
    await close(api, session_id)
