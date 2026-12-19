"""A failure whose text holds characters Postgres refuses, on a REAL Postgres and Redis: it is recorded at every place a
session's log, its queue and its turn's row store such a text, each of those characters replaced.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import ResolvedInput, RewindResult, SessionRuntime
from tai42_contract.app import tai42_app
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations.sessions import close_session, fork_session, rewind_session

from .._textless_errors import textless_errors
from .conftest import SessionWorld, notifications_on_the_real_redis, owner_notices, turn_row

pytestmark = pytest.mark.integration

_RAISED = "cut\x00off \ud83d"
_STORED = "cut\ufffdoff \ufffd"


@pytest.mark.parametrize(
    ("raised", "stored"), [("cut\x00off", "cut\ufffdoff"), ("lone \ud83d", "lone \ufffd")], ids=["NUL", "surrogate"]
)
async def test_a_turn_that_raised_ends_with_one_text_on_its_error_and_its_row(
    world: SessionWorld, raised: str, stored: str
) -> None:
    async def raising(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        raise RuntimeError(raised)
        yield  # pragma: no cover - makes this a generator

    world.kind.turn = raising  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "turn_failed", "message": stored, "fails_turn": True}
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", stored)
    await world.released(session_id)


@textless_errors
async def test_a_turn_whose_raise_gives_no_text_ends_with_its_type_on_its_error_and_its_row(
    world: SessionWorld, error: Exception
) -> None:
    async def raising(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        raise error
        yield  # pragma: no cover - makes this a generator

    world.kind.turn = raising  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    (written,) = await world.events_named(session_id, "error")
    assert written.data == {"code": "turn_failed", "message": type(error).__name__, "fails_turn": True}
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", type(error).__name__)
    await world.released(session_id)


async def test_a_command_the_kind_refused_is_left_unapplied_with_its_error(world: SessionWorld) -> None:
    async def refusing(rt: SessionRuntime, turn: int) -> RewindResult:
        raise RuntimeError(_RAISED)

    world.kind.rewind = refusing  # type: ignore[method-assign]
    session_id = await world.opened_with_a_turn()
    await rewind_session(session_id, turn=1)

    (error,) = await world.until_event(session_id, "error")
    assert error.data == {"code": "rewind_refused", "message": _STORED}
    await world.released(session_id)


async def test_a_fork_that_raised_fails_under_one_text_on_both_logs(world: SessionWorld) -> None:
    source = await world.opened_with_a_turn()
    world.kind.fork_raises = _RAISED
    forked = str((await fork_session(source))["id"])

    (failed,) = await world.until_event(forked, "session.failed")
    (error,) = await world.until_event(source, "error")
    assert failed.data == {"code": "fork_failed", "message": _STORED}
    assert error.data == failed.data


async def test_the_kind_s_own_failure_is_written_on_the_queue_and_fails_the_session(world: SessionWorld) -> None:
    session_id = await world.opened(keep_running=True)
    await world.runtime.fail("engine_lost", _RAISED)

    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == {"code": "engine_lost", "message": _STORED}
    await world.released(session_id)


async def test_the_engine_s_reported_end_is_the_session_s_error_and_its_open_work_is_lost_for_the_platform_s_cause(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    await world.runtime.engine_gone(_RAISED)

    (error,) = await world.until_event(session_id, "error")
    assert error.data == {"code": "engine_gone", "message": _STORED}
    (lost,) = await world.events_named(session_id, "background.lost")
    assert lost.data == {"work_id": "w1", "cause": "engine gone"}
    await world.released(session_id)


async def test_a_shutdown_s_failure_at_the_close_is_the_owner_s_notice_and_the_log_s_event(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications_on_the_real_redis(monkeypatch)
    session_id = await world.opened(keep_running=True)
    world.kind.shutdown_failure = _RAISED
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")

    (failed,) = await world.events_named(session_id, "kind.shutdown_failed")
    assert failed.data == {"cause": _STORED}
    (notice,) = await owner_notices(session_id)
    assert _STORED in notice


@pytest.fixture
async def raising_tool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A tool in every session's reach that raises the refused text."""

    @tai42_app.tools.tool(force=True)
    async def failure_probe_raising() -> str:
        """Raise."""
        raise RuntimeError(_RAISED)

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["failure_probe_*"]')
    reset_all_settings()
    try:
        yield "failure_probe_raising"
    finally:
        tai42_app.tools.remove_tool("failure_probe_raising")


async def test_a_bridge_call_whose_tool_raised_ends_with_one_text_on_its_result_and_its_entry(
    world: SessionWorld, raising_tool: str
) -> None:
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", raising_tool, {})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "turn.ended")

    (result,) = await world.events_named(session_id, "bridge.result")
    assert result.data == {"call_id": "c-1", "name": raising_tool, "ok": False, "error": _STORED}
    (entry,) = (await turn_row(session_id, 1)).calls
    assert (entry["call_id"], entry["ok"], entry["error"]) == ("c-1", False, _STORED)
    await world.released(session_id)
