"""A run's working-signal loop lives while drives hold it: holds, releases, stop and the loop's own end."""

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.settings import conversations_settings

from ._working_signal_support import (
    LOGGER,
    ROUTE,
    actives,
    clears,
    install_run_target,
    manual_clock_env,
    record,
    settle,
)
from .conftest import _channel_route

RUN = "run-1"

pytestmark = pytest.mark.usefixtures(manual_clock_env.__name__)


def _enter(run_id: str = RUN) -> contextlib.AbstractContextManager[None]:
    held = working_signal.hold(run_id, route_name="line", client_address="+15550002222")
    held.__enter__()
    return held


def _exit(held: contextlib.AbstractContextManager[None]) -> None:
    held.__exit__(None, None, None)


async def _assert_from_now(run_id: str = RUN) -> None:
    """Empty the run's standing set so a stretch opens and the loop asserts at once."""
    working_signal.resumed(run_id, "answered", pending=[])
    await settle()


async def test_two_holds_share_one_loop_and_the_last_release_ends_it(manual_clock_env):
    clock, channel, _ = manual_clock_env
    first = _enter()
    signal = working_signal._SIGNALS[RUN]
    second = _enter()
    assert working_signal._SIGNALS[RUN] is signal
    await _assert_from_now()
    assert len(actives(channel)) == 1

    _exit(first)
    await clock.advance(20.0)
    assert working_signal.has_loop(RUN)
    assert len(actives(channel)) == 2

    _exit(second)
    await settle()
    assert not working_signal.has_loop(RUN)
    assert signal.task is not None
    assert signal.task.done()
    assert len(clears(channel)) == 1


async def test_a_release_never_ends_a_loop_that_replaced_its_own(manual_clock_env):
    _, channel, _ = manual_clock_env
    first = _enter()
    working_signal.stop(RUN)
    await settle()
    second = _enter()
    replacement = working_signal._SIGNALS[RUN]

    _exit(first)
    await settle()

    assert working_signal._SIGNALS[RUN] is replacement
    assert replacement.holds == 1
    assert replacement.task is not None
    assert not replacement.task.done()
    _exit(second)
    await settle()
    assert not working_signal.has_loop(RUN)
    assert channel.calls == []


async def test_overlapping_holds_end_with_the_last_holder_whichever_started_the_loop(manual_clock_env):
    clock, channel, _ = manual_clock_env
    creator = _enter()
    joiner = _enter()
    await _assert_from_now()

    _exit(creator)
    await clock.advance(20.0)
    assert len(actives(channel)) == 2
    assert clears(channel) == []

    _exit(joiner)
    await settle()
    assert not working_signal.has_loop(RUN)
    assert len(clears(channel)) == 1


async def test_a_release_with_nothing_shown_clears_nothing(manual_clock_env):
    clock, channel, _ = manual_clock_env
    held = _enter()
    await clock.advance(60.0)
    _exit(held)
    await settle()
    assert not working_signal.has_loop(RUN)
    assert channel.calls == []


@pytest.mark.parametrize(("installation", "own"), [("0", None), ("60", 0)])
async def test_a_held_run_on_a_route_with_the_indicator_off_shows_nothing(
    manual_clock_env, monkeypatch, installation, own
):
    clock, channel, _ = manual_clock_env
    monkeypatch.setenv("CONVERSATIONS_WORKING_SIGNAL_MAX_SECONDS", installation)
    conversations_settings.cache_clear()
    install_run_target(monkeypatch, route=_channel_route(working_signal_max_seconds=own))
    held = _enter()
    working_signal.resumed(RUN, "answered", pending=[])
    await clock.advance(60.0)
    assert not working_signal.has_loop(RUN)
    _exit(held)
    await settle()
    assert channel.calls == []


@pytest.mark.parametrize(("installation", "own"), [("60", 20), ("60", 100), ("0", 40)])
async def test_a_held_run_shows_the_indicator_up_to_its_route_s_own_ceiling(
    manual_clock_env, monkeypatch, installation, own
):
    clock, channel, _ = manual_clock_env
    monkeypatch.setenv("CONVERSATIONS_WORKING_SIGNAL_MAX_SECONDS", installation)
    conversations_settings.cache_clear()
    install_run_target(monkeypatch, route=_channel_route(working_signal_max_seconds=own))
    held = _enter()
    await _assert_from_now()
    await clock.advance(200.0)
    assert len(actives(channel)) == own / 20
    assert len(clears(channel)) == 1
    _exit(held)


async def test_a_target_resolution_failure_logs_one_error_and_evicts_the_loop(manual_clock_env, monkeypatch, caplog):
    _, channel, _ = manual_clock_env
    install_run_target(monkeypatch, fail=True)
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        held = _enter()
        await settle()

    assert not working_signal.has_loop(RUN)
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
    # Every later call for the run finds no loop and does nothing.
    _exit(held)
    working_signal.resumed(RUN, "q", pending=[])
    working_signal.stop(RUN)
    await settle()
    assert channel.calls == []


async def test_a_newest_inbound_read_fault_logs_an_error_and_evicts_the_loop(manual_clock_env, caplog):
    clock, channel, store = manual_clock_env
    held = _enter()
    await _assert_from_now()
    store.fail_newest_reads = True

    with caplog.at_level(logging.ERROR, logger=LOGGER):
        # The next refresh reads the conversation's newest inbound to name it in the frame.
        await clock.advance(20.0)

    assert not working_signal.has_loop(RUN)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors
    assert all(RUN in r.getMessage() and "+15550002222" in r.getMessage() for r in errors)
    # No frame goes out without the message it names.
    assert len(actives(channel)) == 1
    assert clears(channel) == []
    _exit(held)
    working_signal.stop(RUN)
    await settle()
    assert len(channel.calls) == 1


async def test_the_runs_record_out_of_flight_ends_the_loop_and_a_missing_one_does_not(manual_clock_env):
    clock, channel, store = manual_clock_env
    held = _enter()
    await _assert_from_now()
    await clock.advance(20.0)  # the tick reads the run's record: not there yet, so the loop goes on
    assert RUN in store.record_reads
    assert len(actives(channel)) == 2

    store.records[RUN] = record(RUN, status=DeliveryStatus.PROVISIONAL)
    await clock.advance(20.0)

    assert not working_signal.has_loop(RUN)
    assert len(actives(channel)) == 2
    assert len(clears(channel)) == 1
    _exit(held)


async def test_a_held_run_whose_record_left_flight_shows_nothing_and_its_loop_ends(manual_clock_env):
    _, channel, store = manual_clock_env
    store.records[RUN] = record(RUN, status=DeliveryStatus.DELIVERED)
    held = _enter()
    await _assert_from_now()

    assert not working_signal.has_loop(RUN)
    assert RUN not in working_signal._SIGNALS
    assert channel.calls == []
    _exit(held)
    await settle()
    assert channel.calls == []


def _owed_by_a_session(status: DeliveryStatus, *, target_kind: str = "session", pending: bool = True):
    """The run's record in ``status``, its reply a later record's of a ``target_kind`` target while ``pending``."""
    owed = {"reply_pending": pending, "target_kind": target_kind, "target_name": "s-1"}
    return record(RUN, status=status).model_copy(update=owed)


@pytest.mark.parametrize("status", [DeliveryStatus.SILENT, DeliveryStatus.PROVISIONAL, DeliveryStatus.DELIVERED])
async def test_a_record_whose_reply_a_session_owes_keeps_the_loop_until_the_session_s_turn_ended(
    manual_clock_env, status
):
    clock, channel, store = manual_clock_env
    store.records[RUN] = _owed_by_a_session(status)
    working_signal.start_turn(store.records[RUN], ROUTE)
    await clock.advance(20.0)
    assert len(actives(channel)) == 2

    store.records[RUN] = _owed_by_a_session(status, pending=False)
    await clock.advance(20.0)

    assert not working_signal.has_loop(RUN)
    assert (len(actives(channel)), len(clears(channel))) == (2, 1)


async def test_a_landed_record_whose_reply_a_parked_tool_owes_ends_the_loop(manual_clock_env):
    clock, _, store = manual_clock_env
    working_signal.start_turn(record(RUN), ROUTE)
    await settle()
    store.records[RUN] = _owed_by_a_session(DeliveryStatus.SILENT, target_kind="tool")

    await clock.advance(20.0)

    assert not working_signal.has_loop(RUN)


async def test_stop_ends_a_held_loop_and_clears_once(manual_clock_env):
    _, channel, _ = manual_clock_env
    held = _enter()
    signal = working_signal._SIGNALS[RUN]
    await _assert_from_now()

    working_signal.stop(RUN)
    assert signal.task is not None
    with contextlib.suppress(asyncio.CancelledError):
        await signal.task

    assert len(clears(channel)) == 1
    _exit(held)
    await settle()
    assert len(clears(channel)) == 1
