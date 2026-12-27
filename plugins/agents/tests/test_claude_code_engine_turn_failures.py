"""Which of the errors the drive writes on a turn fail it: the ones that end it."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.error_codes import ErrorCode

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous, let_pass
from ._claude_turn_engine import TurnEngine

BOUND = ErrorCode.TURN_BOUND.value
RESULT_ERROR = ErrorCode.ENGINE_RESULT_ERROR.value
TIMEOUT = ErrorCode.TURN_TIMEOUT.value


async def _connecting() -> bool:
    await asyncio.Event().wait()
    return True


@pytest.mark.parametrize(("subtype", "code"), [("error_max_turns", BOUND), ("error_during_execution", RESULT_ERROR)])
@asynchronous
async def test_a_turns_own_error_result_fails_it(tmp_path: Path, subtype: str, code: str) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.error_result(uuid, subtype=subtype, errors=["a"]))
        assert engine.turns_failed() == engine.errors() == [(1, code)]
        assert engine.is_done(1)


@asynchronous
async def test_a_failed_reply_is_logged_as_its_error_alone(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.result(uuid, text="API Error: 500") | {"is_error": True})
        assert engine.log() == ["1 error API Error: 500", "1 figures 5 2 0.00012", "1 done"]


@asynchronous
async def test_an_error_result_of_another_turn_in_its_window_leaves_the_turn_to_its_own_result(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.error_result("another's", subtype="error_during_execution", errors=["a"]))
        assert not engine.is_done(1)
        await engine.read(frames.result(uuid, text="done"))
        assert engine.errors() == [(1, RESULT_ERROR)]
        assert engine.turns_failed() == []
        assert engine.is_done(1)


@asynchronous
async def test_an_engines_turn_is_failed_by_its_error_result(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("a"), frames.error_result(subtype="error_during_execution", errors=["a"]))
        engine.open_engine_turn(1)
        await engine.until(lambda: engine.is_done(1))
        assert engine.turns_failed() == [(1, RESULT_ERROR)]


@asynchronous
async def test_a_turn_past_its_time_is_failed_by_its_timeout(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, turn_timeout_seconds=60).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        uuid = await engine.sent_turn(1)
        let_pass(60)
        await engine.until(lambda: engine.interrupts_answered == 1)
        await engine.read(frames.interrupted_result(uuid))
        assert engine.turns_failed() == [(1, TIMEOUT)]


@asynchronous
async def test_a_turn_its_clients_messages_ended_with_an_error_in_is_failed_by_it(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        assert await engine.drive.fail_turn("unreadable")
        assert engine.turns_failed() == [(1, RESULT_ERROR)]


@asynchronous
async def test_a_held_turn_its_clients_messages_ended_with_an_error_in_is_failed_by_it_under_its_number(
    tmp_path: Path,
) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("a"))
        assert await engine.drive.fail_turn("unreadable")
        engine.open_engine_turn(1)
        await engine.until(lambda: engine.is_done(1))
        assert engine.turns_failed() == [(1, RESULT_ERROR)]


@asynchronous
async def test_a_turn_that_took_in_a_held_one_ended_with_an_error_goes_on_after_it(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("a"))
        assert await engine.drive.fail_turn("unreadable")
        engine.connect = _connecting
        engine.turn(1)
        await engine.until(lambda: engine.errors() != [])
        assert engine.errors() == [(1, RESULT_ERROR)]
        assert engine.turns_failed() == []
        assert not engine.is_done(1)


@pytest.mark.parametrize("ends_turn", [True, False])
@asynchronous
async def test_an_error_reported_on_the_turn_that_runs_fails_it_where_it_ends_it(
    tmp_path: Path, ends_turn: bool
) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        engine.drive.report_error(ErrorCode.LOGIN_FAILED, "no login", ends_turn=ends_turn)
        assert engine.errors() == [(1, "login_failed")]
        assert engine.turns_failed() == ([(1, "login_failed")] if ends_turn else [])


@asynchronous
async def test_an_error_held_for_the_next_turn_does_not_fail_it(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.drive.report_error(ErrorCode.REMOTE_CONTROL_REFUSED, "refused")
        await engine.sent_turn(1)
        assert engine.errors() == [(1, "remote_control_refused")]
        assert engine.turns_failed() == []
