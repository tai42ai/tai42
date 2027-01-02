"""``signal_working``: what it answers, and that it acts on the signal of the run it is called in."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from tai42_contract.interactions import reset_park_completion, set_park_completion
from tai42_contract.tools import tool_call_frame

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.completion_target import DELIVER_TOOL_COMPLETION_NAME
from tai42_skeleton.interactions.asker_context import AnsweredConversation, SessionAsker, session_asker
from tai42_skeleton.tools.builtin import working_signal as builtin
from tai42_skeleton.tools.builtin.working_signal import signal_working

from ...conversations._working_signal_support import (
    CHANNEL,
    OUR_IDENTITY,
    ROUTE,
    USER_ADDRESS,
    actives,
    clears,
    install_app,
    manual_clock_env,
    record,
    settle,
)
from ...conversations.conftest import _api_route, _channel_route

__all__ = ["manual_clock_env"]

TURN = "turn-1"


@pytest.fixture
def in_turn():
    """The body runs in the turn of the message ``turn-1``."""
    token = set_park_completion(DELIVER_TOOL_COMPLETION_NAME, {"message_id": TURN})
    yield
    reset_park_completion(token)


def _answers(monkeypatch: pytest.MonkeyPatch, route: Any) -> None:
    async def answered():
        return None if route is None else (route, USER_ADDRESS)

    monkeypatch.setattr(builtin, "answered_conversation", answered)


async def test_a_start_shows_and_a_stop_hides_the_signal_of_the_turn(manual_clock_env, in_turn, monkeypatch):
    _, channel, _ = manual_clock_env
    _answers(monkeypatch, ROUTE)
    working_signal.start_turn(record(TURN), ROUTE)
    await settle()

    assert await signal_working("start", 20.0) == {"signal": "shown", "seconds": 20.0}
    await settle()
    assert len(actives(channel)) == 2

    assert await signal_working("stop") == {"signal": "hidden"}
    await settle()
    assert len(clears(channel)) == 1


async def test_a_start_answers_the_time_given(manual_clock_env, in_turn, monkeypatch):
    _answers(monkeypatch, ROUTE)
    assert await signal_working("start") == {"signal": "shown", "seconds": 60.0}
    assert await signal_working("start", 500.0) == {"signal": "shown", "seconds": 60.0}


@pytest.mark.parametrize("action", ["start", "stop"])
async def test_a_run_in_no_conversation_has_no_signal(manual_clock_env, action):
    assert await signal_working(action) == {"signal": "none", "why": "no conversation"}
    with tool_call_frame("some_tool"):
        assert await signal_working(action) == {"signal": "none", "why": "no conversation"}


async def test_a_conversation_that_cannot_be_placed_is_none_and_logged(manual_clock_env, in_turn, monkeypatch, caplog):
    async def gone():
        raise RuntimeError("the record is gone")

    monkeypatch.setattr(builtin, "answered_conversation", gone)
    assert await signal_working("start") == {"signal": "none", "why": "no conversation"}
    assert "the record is gone" in caplog.text


@pytest.mark.parametrize("action", ["start", "stop"])
async def test_a_channel_without_a_signal_is_named(manual_clock_env, in_turn, monkeypatch, action):
    class Silent:
        working_signal_expiry_seconds = None

    install_app(monkeypatch, Silent())
    _answers(monkeypatch, ROUTE)
    assert await signal_working(action) == {"signal": "none", "why": f"no working signal on {CHANNEL}"}


async def test_the_api_door_has_no_signal(manual_clock_env, in_turn, monkeypatch):
    route = _api_route()
    _answers(monkeypatch, route)
    assert await signal_working("start") == {"signal": "none", "why": f"no working signal on {route.door}"}


@pytest.mark.parametrize("action", ["start", "stop"])
async def test_a_ceiling_of_0_answers_that_the_signal_is_off(manual_clock_env, in_turn, monkeypatch, action):
    _, channel, _ = manual_clock_env
    off = _channel_route(channel=CHANNEL, our_identity=OUR_IDENTITY, working_signal_max_seconds=0)
    _answers(monkeypatch, off)
    assert await signal_working(action) == {"signal": "none", "why": "the signal is off"}
    await settle()
    assert channel.calls == []


async def test_a_call_of_a_session_has_no_signal_of_its_own(manual_clock_env):
    """A session's call runs under a delivery id of its own, never the id of the loop its turn runs."""

    asker = Mock(
        spec=SessionAsker, answered_conversation=AsyncMock(return_value=AnsweredConversation(ROUTE, USER_ADDRESS))
    )
    _, channel, _ = manual_clock_env
    working_signal.start_turn(record(TURN), ROUTE)
    with session_asker(asker), tool_call_frame("signal_working"):
        assert await signal_working("stop") == {"signal": "none", "why": "no conversation"}
    await settle()
    assert working_signal.has_loop(TURN)
    assert clears(channel) == []
