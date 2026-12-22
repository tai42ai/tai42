"""The input routes of this worker waiting on their turn: answered by the holder that runs their command, or queued."""

from __future__ import annotations

from tai42_skeleton.sessions.actor.started_turns import answer_queued_behind, expect_started, forget_started


async def test_the_routes_of_a_session_are_answered_queued_behind_another_command_and_no_other_route_is() -> None:
    acted_on = expect_started("s-1", 1)
    behind = expect_started("s-1", 2)
    elsewhere = expect_started("s-2", 3)
    try:
        answer_queued_behind("s-1", 1)
        assert behind.done()
        assert behind.result() is None
        assert not acted_on.done()
        assert not elsewhere.done()

        answer_queued_behind("s-1", 1)
        assert not acted_on.done()
        assert not elsewhere.done()
    finally:
        for command_id in (1, 2, 3):
            forget_started(command_id)


async def test_a_holder_s_own_act_answers_every_route_of_its_session_queued() -> None:
    first = expect_started("s-1", 1)
    second = expect_started("s-1", 2)
    try:
        answer_queued_behind("s-1", None)
        assert (first.result(), second.result()) == (None, None)
    finally:
        for command_id in (1, 2):
            forget_started(command_id)


async def test_a_route_forgotten_is_answered_by_nothing() -> None:
    forgotten = expect_started("s-1", 2)
    forget_started(2)
    answer_queued_behind("s-1", 1)
    assert not forgotten.done()
