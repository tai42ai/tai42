"""A run shows and hides its working signal by hand: ``show`` and ``hide`` on a live loop, and on a run with none."""

from __future__ import annotations

import pytest

from tai42_skeleton.conversations import working_signal

from ._working_signal_support import (
    ROUTE,
    TARGET,
    USER_ADDRESS,
    actives,
    clears,
    manual_clock_env,
    record,
    settle,
)
from .conftest import _channel_route

RUN = "run-1"

pytestmark = pytest.mark.usefixtures(manual_clock_env.__name__)


async def _show(run_id: str, seconds: float | None = None, *, route=ROUTE) -> float:
    """Show, and let the loop take it before the test moves the clock: the stretch runs from there."""
    given = working_signal.show(run_id, seconds, route=route, client_address=USER_ADDRESS)
    await settle()
    return given


async def test_a_show_on_a_live_loop_asserts_now_and_restarts_the_stretch(manual_clock_env):
    clock, channel, _ = manual_clock_env
    working_signal.start_turn(record("turn-1"), ROUTE)
    await clock.advance(10.0)
    assert len(actives(channel)) == 1

    assert await _show("turn-1", 30.0) == 30.0
    assert len(actives(channel)) == 2

    # The stretch runs from the show: a refresh 20 s after it, its end 30 s after it.
    await clock.advance(29.0)
    assert len(actives(channel)) == 3
    assert clears(channel) == []
    await clock.advance(1.0)
    assert len(clears(channel)) == 1
    assert working_signal.has_loop("turn-1")


async def test_a_question_closed_after_a_shown_stretch_opens_one_of_the_ceiling(manual_clock_env):
    clock, channel, _ = manual_clock_env
    working_signal.start_turn(record("turn-1"), ROUTE)
    await _show("turn-1", 10.0)
    await clock.advance(10.0)
    working_signal.question_sent("turn-1", "q")
    working_signal.question_answered("turn-1", "q")
    await settle()
    shown = len(clears(channel))

    await clock.advance(59.0)
    assert len(clears(channel)) == shown
    await clock.advance(1.0)
    assert len(clears(channel)) == shown + 1


async def test_a_show_while_a_question_stands_waits_for_the_last_close_and_keeps_its_time(manual_clock_env):
    clock, channel, _ = manual_clock_env
    working_signal.start_turn(record("turn-1"), ROUTE)
    working_signal.question_sent("turn-1", "q1")
    working_signal.question_sent("turn-1", "q2")
    await settle()
    channel.calls.clear()

    await _show("turn-1", 10.0)
    await clock.advance(30.0)
    working_signal.question_answered("turn-1", "q1")
    await clock.advance(30.0)
    assert channel.calls == []

    working_signal.question_answered("turn-1", "q2")
    await settle()
    await clock.advance(9.0)
    assert len(actives(channel)) == 1
    assert clears(channel) == []
    await clock.advance(1.0)
    assert len(clears(channel)) == 1


@pytest.mark.parametrize("seconds", [None, 500.0])
async def test_the_ceiling_is_the_time_of_a_show_that_names_none_or_a_longer_one(manual_clock_env, seconds):
    clock, channel, _ = manual_clock_env
    assert await _show(RUN, seconds) == 60.0
    await clock.advance(59.0)
    assert clears(channel) == []
    await clock.advance(1.0)
    assert len(clears(channel)) == 1


async def test_a_routes_own_ceiling_cuts_the_time(manual_clock_env):
    route = _channel_route(channel=TARGET[0], our_identity=TARGET[1], working_signal_max_seconds=15.0)
    assert await _show(RUN, 40.0, route=route) == 15.0


async def test_a_show_with_no_loop_makes_one_that_ends_with_its_stretch(manual_clock_env):
    clock, channel, store = manual_clock_env
    await _show(RUN, 45.0)
    await clock.advance(44.0)
    # No record carries a resumed run's id, and the refreshes go on.
    assert RUN in store.record_reads
    assert len(actives(channel)) == 3
    assert working_signal.has_loop(RUN)

    await clock.advance(1.0)
    assert len(clears(channel)) == 1
    assert not working_signal.has_loop(RUN)


async def test_a_show_whose_loop_cannot_start_raises(monkeypatch):
    def refuse(coro, **_kwargs):
        coro.close()
        raise RuntimeError("no task")

    monkeypatch.setattr(working_signal, "spawn_root_task", refuse)
    with pytest.raises(RuntimeError, match="no task"):
        await _show(RUN, 10.0)
    assert not working_signal.has_loop(RUN)


async def test_a_made_loop_ends_at_the_question_that_ends_its_stretch(manual_clock_env):
    _, channel, _ = manual_clock_env
    await _show(RUN, 45.0)
    working_signal.question_sent(RUN, "q")
    await settle()
    assert len(clears(channel)) == 1
    assert not working_signal.has_loop(RUN)


async def test_a_hide_ends_a_made_loop(manual_clock_env):
    _, channel, _ = manual_clock_env
    await _show(RUN, 45.0)
    working_signal.hide(RUN)
    await settle()
    assert (len(actives(channel)), len(clears(channel))) == (1, 1)
    assert not working_signal.has_loop(RUN)


async def test_a_made_loop_a_drive_holds_outlives_its_stretch(manual_clock_env):
    clock, channel, _ = manual_clock_env
    await _show(RUN, 10.0)
    with working_signal.hold(RUN, route_name="line", client_address=USER_ADDRESS):
        await clock.advance(10.0)
        assert len(clears(channel)) == 1
        assert working_signal.has_loop(RUN)
    await settle()
    assert not working_signal.has_loop(RUN)


async def test_a_hide_clears_once_and_a_question_closed_after_it_shows_nothing(manual_clock_env):
    clock, channel, _ = manual_clock_env
    working_signal.start_turn(record("turn-1"), ROUTE)
    await settle()

    working_signal.hide("turn-1")
    await settle()
    working_signal.question_sent("turn-1", "q")
    working_signal.question_answered("turn-1", "q")
    working_signal.resumed("turn-1", "q", pending=[])
    await clock.advance(60.0)

    assert (len(actives(channel)), len(clears(channel))) == (1, 1)


@pytest.mark.parametrize("asked", ["before the hide", "after the hide"])
async def test_a_show_after_a_hide_waits_for_the_close_of_the_standing_question(manual_clock_env, asked):
    clock, channel, _ = manual_clock_env
    working_signal.start_turn(record("turn-1"), ROUTE)
    await settle()
    if asked == "before the hide":
        working_signal.question_sent("turn-1", "q")
    working_signal.hide("turn-1")
    await settle()
    if asked == "after the hide":
        working_signal.question_sent("turn-1", "q")
    channel.calls.clear()

    await _show("turn-1", 10.0)
    await clock.advance(30.0)
    assert channel.calls == []

    working_signal.question_answered("turn-1", "q")
    await settle()
    await clock.advance(9.0)
    assert (len(actives(channel)), len(clears(channel))) == (1, 0)
    await clock.advance(1.0)
    assert (len(actives(channel)), len(clears(channel))) == (1, 1)


async def test_a_hide_takes_back_a_show_that_waits(manual_clock_env):
    clock, channel, _ = manual_clock_env
    working_signal.start_turn(record("turn-1"), ROUTE)
    working_signal.question_sent("turn-1", "q")
    await settle()
    channel.calls.clear()

    await _show("turn-1", 10.0)
    working_signal.hide("turn-1")
    working_signal.question_answered("turn-1", "q")
    await clock.advance(30.0)
    assert channel.calls == []


async def test_a_show_after_a_hide_brings_the_signal_back_for_its_time_alone(manual_clock_env):
    clock, channel, _ = manual_clock_env
    working_signal.start_turn(record("turn-1"), ROUTE)
    await settle()
    working_signal.hide("turn-1")

    await _show("turn-1", 10.0)
    await clock.advance(10.0)
    assert (len(actives(channel)), len(clears(channel))) == (2, 2)

    working_signal.question_sent("turn-1", "q")
    working_signal.question_answered("turn-1", "q")
    await clock.advance(30.0)
    assert len(actives(channel)) == 2


async def test_the_turns_end_ends_a_shown_loop(manual_clock_env):
    clock, channel, _ = manual_clock_env
    working_signal.start_turn(record("turn-1"), ROUTE)
    await _show("turn-1", 50.0)

    working_signal.stop("turn-1")
    await settle()
    shown = len(actives(channel))
    await clock.advance(50.0)
    assert len(actives(channel)) == shown
    assert len(clears(channel)) == 1
