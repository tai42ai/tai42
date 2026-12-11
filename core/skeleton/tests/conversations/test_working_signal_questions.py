"""The working-signal loop pauses while a question the run waits on stands and shows the indicator again after.

Every frame names the conversation's newest inbound medium id, read from the store at the frame,
whatever started or resumed the run.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.models import DeliveryStatus

from ._working_signal_support import (
    LOGGER,
    OTHER_ADDRESS,
    TARGET,
    CountingChannel,
    ManualClock,
    SignalStore,
    actives,
    clears,
    install_app,
    install_clock,
    install_run_target,
    install_store,
    record,
    settle,
    stop_all,
)

RUN = "run-1"
THREAD = "bridge:line:+15550002222"


@pytest.fixture
async def env(monkeypatch):
    # A 25 s lifetime and a 5 s margin refresh every 20 s, so a 60 s stretch fits 3 asserts.
    monkeypatch.setenv("CONVERSATIONS_WORKING_SIGNAL_MAX_SECONDS", "60")
    monkeypatch.setenv("CONVERSATIONS_WORKING_SIGNAL_REFRESH_MARGIN_SECONDS", "5")
    clock = install_clock(monkeypatch, ManualClock())
    channel = CountingChannel()
    install_app(monkeypatch, channel)
    store = SignalStore()
    install_store(monkeypatch, store)
    install_run_target(monkeypatch)
    yield clock, channel, store
    await stop_all()


@contextlib.contextmanager
def _held():
    with working_signal.hold(RUN, thread_id=THREAD):
        yield


async def test_a_fresh_run_loop_shows_nothing_until_no_question_it_sent_stands(env):
    clock, channel, store = env
    store.newest[TARGET] = "mid-1"
    with _held():
        await clock.advance(40.0)
        assert channel.calls == []

        working_signal.resumed(RUN, "x", pending=["y"])
        await clock.advance(40.0)
        assert channel.calls == []

        working_signal.resumed(RUN, "y", pending=[])
        await settle()
        assert actives(channel) == [(True, TARGET[2], "mid-1")]


async def test_a_turns_frames_carry_the_conversations_newest_inbound_medium_id_not_its_provider_id(env):
    _, channel, store = env
    store.newest[TARGET] = "mid-1"
    working_signal.start_turn(record("turn-1", provider_message_id="ev-1"))
    await settle()

    assert actives(channel) == [(True, TARGET[2], "mid-1")]


async def test_a_turn_loop_pauses_for_a_standing_sibling_and_frames_the_newest_inbound_after(env):
    clock, channel, store = env
    store.newest[TARGET] = "mid-1"
    rec = record("turn-1")
    working_signal.start_turn(rec)
    await settle()
    assert actives(channel) == [(True, TARGET[2], "mid-1")]

    working_signal.resumed(rec.message_id, "x", pending=["y"])
    await clock.advance(40.0)
    assert len(clears(channel)) == 1
    assert len(actives(channel)) == 1

    working_signal.resumed(rec.message_id, "y", pending=[])
    await settle()
    assert actives(channel)[-1] == (True, TARGET[2], "mid-1")
    assert len(actives(channel)) == 2


async def test_a_run_resumed_by_an_answer_from_no_message_frames_the_conversations_newest_inbound(env):
    """An answer given elsewhere (a form, an operator, a caller, an expiry) carries no message of the user's."""
    _, channel, store = env
    store.newest[TARGET] = "m-1"
    with _held():
        working_signal.resumed(RUN, "q", pending=[])
        await settle()

        assert actives(channel) == [(True, TARGET[2], "m-1")]


async def test_a_run_resumed_by_an_answer_over_the_medium_frames_that_answers_id(env):
    """The answer's own message was recorded as the newest inbound before its drive resumed the run."""
    _, channel, store = env
    store.newest[TARGET] = "m-1"
    with _held():
        working_signal.question_sent(RUN, "q")
        await settle()
        store.newest[TARGET] = "m-2"
        working_signal.resumed(RUN, "q", pending=[])
        await settle()

        assert actives(channel) == [(True, TARGET[2], "m-2")]


async def test_a_run_resumed_by_another_participants_answer_frames_this_users_newest_inbound(env):
    """The run waits on the other person's answer, so its own user is shown nothing meanwhile."""
    clock, channel, store = env
    store.newest[TARGET] = "m-1"
    store.newest[(TARGET[0], TARGET[1], OTHER_ADDRESS)] = "m-other"
    with _held():
        working_signal.resumed(RUN, "x", pending=["z"])
        await clock.advance(40.0)
        assert channel.calls == []

        working_signal.resumed(RUN, "z", pending=[])
        await settle()
        assert actives(channel) == [(True, TARGET[2], "m-1")]


async def test_a_resumed_run_on_a_conversation_with_no_inbound_frames_none(env):
    _, channel, _ = env
    with _held():
        working_signal.resumed(RUN, "q", pending=[])
        await settle()

        assert actives(channel) == [(True, TARGET[2], None)]


async def test_each_frame_reads_the_newest_inbound_afresh(env):
    clock, channel, store = env
    store.newest[TARGET] = "m-1"
    with _held():
        working_signal.resumed(RUN, "q", pending=[])
        await settle()
        store.newest[TARGET] = "m-2"
        await clock.advance(20.0)

        assert [frame[2] for frame in actives(channel)] == ["m-1", "m-2"]


async def test_a_clear_frame_carries_the_newest_inbound_like_an_assert(env):
    _, channel, store = env
    store.newest[TARGET] = "m-1"
    rec = record("turn-1")
    working_signal.start_turn(rec)
    await settle()
    store.newest[TARGET] = "m-2"

    working_signal.question_sent(rec.message_id, "q")
    await settle()

    assert clears(channel) == [(False, TARGET[2], "m-2")]


async def test_a_failed_read_of_the_newest_inbound_is_logged_and_ends_the_loop(env, caplog):
    clock, channel, store = env
    working_signal.start_turn(record("turn-1"))
    await settle()
    assert len(actives(channel)) == 1
    store.fail_newest_reads = True

    with caplog.at_level(logging.ERROR, logger=LOGGER):
        await clock.advance(20.0)

    assert not working_signal.has_loop("turn-1")
    assert len(actives(channel)) == 1
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors
    assert all("turn-1" in r.getMessage() for r in errors)


async def test_the_ceiling_ends_a_stretch_never_the_loop(env):
    clock, channel, _ = env
    with _held():
        working_signal.resumed(RUN, "x", pending=[])
        await clock.advance(200.0)
        assert len(actives(channel)) == 3
        assert len(clears(channel)) == 1
        assert working_signal.has_loop(RUN)

        working_signal.resumed(RUN, "y", pending=[])
        await clock.advance(200.0)
        assert len(actives(channel)) == 6
        assert len(clears(channel)) == 2
    await settle()
    assert not working_signal.has_loop(RUN)
    assert len(clears(channel)) == 2


async def test_a_resume_mid_stretch_does_not_restart_the_ceiling(env):
    clock, channel, _ = env
    with _held():
        working_signal.resumed(RUN, "x", pending=[])
        await clock.advance(30.0)
        working_signal.resumed(RUN, "x", pending=[])
        await clock.advance(200.0)
        assert len(actives(channel)) == 3
        assert len(clears(channel)) == 1


async def test_a_question_to_the_user_pauses_and_its_answer_resumes(env):
    clock, channel, _ = env
    rec = record("turn-1")
    working_signal.start_turn(rec)
    await settle()

    working_signal.question_sent(rec.message_id, "q")
    await clock.advance(40.0)
    assert len(clears(channel)) == 1
    assert len(actives(channel)) == 1

    working_signal.question_answered(rec.message_id, "q")
    await settle()
    assert len(actives(channel)) == 2


async def test_a_withdrawn_question_resumes_framing_the_same_newest_inbound(env):
    clock, channel, store = env
    store.newest[TARGET] = "mid-1"
    rec = record("turn-1")
    working_signal.start_turn(rec)
    await settle()

    working_signal.question_sent(rec.message_id, "q")
    await clock.advance(40.0)
    working_signal.question_withdrawn(rec.message_id, "q")
    await settle()

    assert len(clears(channel)) == 1
    assert actives(channel)[-1] == (True, TARGET[2], "mid-1")
    # The resume opened a fresh stretch: three asserts fit it, then one clear.
    await clock.advance(200.0)
    assert len(actives(channel)) == 4
    assert len(clears(channel)) == 2


async def test_withdrawing_an_unknown_question_changes_nothing(env):
    clock, channel, _ = env
    working_signal.start_turn(record("turn-1"))
    await clock.advance(30.0)
    working_signal.question_withdrawn("turn-1", "never-asked")
    await clock.advance(200.0)

    assert len(actives(channel)) == 3
    assert len(clears(channel)) == 1


async def test_a_question_to_another_user_pauses_the_loop_until_its_answer(env):
    """The run waits on another person's answer, so its own user's indicator is cleared and not refreshed."""
    clock, channel, store = env
    store.newest[TARGET] = "mid-1"
    store.newest[(TARGET[0], TARGET[1], OTHER_ADDRESS)] = "m-other"
    rec = record("turn-1")
    working_signal.start_turn(rec)
    await settle()
    assert len(actives(channel)) == 1

    working_signal.question_sent(rec.message_id, "q")
    await clock.advance(50.0)  # inside the 60 s stretch; the other person has not answered yet
    assert len(clears(channel)) == 1
    assert len(actives(channel)) == 1

    working_signal.question_answered(rec.message_id, "q")
    await settle()
    assert actives(channel)[-1] == (True, TARGET[2], "mid-1")
    assert len(actives(channel)) == 2


async def test_an_answer_after_the_record_left_flight_shows_nothing_and_ends_the_loop(env):
    _, channel, store = env
    rec = record("turn-1")
    working_signal.start_turn(rec)
    await settle()
    working_signal.question_sent(rec.message_id, "q")
    await settle()
    assert len(actives(channel)) == 1
    assert len(clears(channel)) == 1

    store.records[rec.message_id] = record(rec.message_id, status=DeliveryStatus.DELIVERED)
    working_signal.question_answered(rec.message_id, "q")
    await settle()

    assert not working_signal.has_loop(rec.message_id)
    assert len(actives(channel)) == 1
    assert len(clears(channel)) == 1


async def test_calls_before_the_user_is_known_are_applied_in_order(env, monkeypatch):
    _, channel, _ = env
    gate = asyncio.Event()
    install_run_target(monkeypatch, gate=gate)
    with _held():
        await settle()
        working_signal.resumed(RUN, "x", pending=[])
        working_signal.question_sent(RUN, "q")
        gate.set()
        await settle()
        assert actives(channel) == []


async def test_a_question_withdrawn_before_its_loop_knows_its_user_leaves_the_loop_showing(env, monkeypatch):
    _, channel, _ = env
    gate = asyncio.Event()
    install_run_target(monkeypatch, gate=gate)
    with _held():
        await settle()
        working_signal.resumed(RUN, "x", pending=[])
        working_signal.question_sent(RUN, "q")
        working_signal.question_withdrawn(RUN, "q")
        gate.set()
        await settle()
        assert len(actives(channel)) == 1
