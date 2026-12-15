"""The Claude sign-in of a ``claude_code`` turn on the holder's side: the engine's ask for the sign-in's code raised as
a ``text`` ask like any other and its answer handed to the engine, and each failure of the sign-in the turn's
``login_failed`` with its whole text, the ask's own end — its withdrawal, its expiry — among them."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.session_driving import SESSION_DEADLINE, close, event, state
from tai42_e2e.stack import TaiStack

from ._claude_support import engine_home, kind_events, played, playing, sent_turn, steps, turn_ended, written_down

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_ADDRESS = "https://claude.ai/oauth/authorize?code=true&state=acme"

#: The engine's question for the sign-in's code, the address its sign-in process printed in it.
_SIGNIN_QUESTION = (
    f"Sign in to Claude for this session. Open {_ADDRESS} in your browser, sign in with your Claude subscription, "
    "and paste here the code the page shows. The code is used once; the sign-in stays on this session's private "
    "disk and the platform never reads it."
)

_SIGNIN_ASK = {"ask": _SIGNIN_QUESTION, "answer_format": "text"}


def _login_failed(message: str) -> dict[str, object]:
    return {"event": "error", "data": {"code": "login_failed", "message": message}}


async def test_the_sign_in_s_ask_is_a_text_ask_and_the_person_s_code_reaches_the_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    turn = [_SIGNIN_ASK, {"event": "message.final", "data": {"text": "signed in"}}]
    number = await sent_turn(api, session_id, steps(turn))
    raised = await event(api, session_id, "ask")
    assert raised["turn"] == number
    assert (raised["data"]["question"], raised["data"]["answer_format"]) == (_SIGNIN_QUESTION, "text")
    assert raised["data"]["on_expiry"] == "resume"
    ask_id = raised["data"]["ask_id"]
    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": "acme-code"})

    await turn_ended(api, session_id, number)
    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert (ended["end"]["ask_id"], ended["end"]["outcome"], ended["end"]["answer"]) == (
        ask_id,
        "answered",
        "acme-code",
    )
    assert (await kind_events(api, session_id, number))[0] == (
        "message.final",
        {"text": "signed in", "structured": None},
    )
    await close(api, session_id)


async def test_a_sign_in_the_person_cancels_ends_the_turn_s_login_with_the_withdrawal_s_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    withdrawn = "the sign-in was withdrawn (cancelled)"
    number = await sent_turn(api, session_id, steps([_SIGNIN_ASK, _login_failed(withdrawn)]))
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    await api.post(f"/api/interactions/{ask_id}/cancel")

    await turn_ended(api, session_id, number)
    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert (ended["end"]["outcome"], ended["end"]["cause"]) == ("withdrawn", "cancelled")
    assert (await kind_events(api, session_id, number))[0] == (
        "error",
        {"code": "login_failed", "message": withdrawn},
    )
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_sign_in_nobody_answers_ends_the_turn_s_login_with_the_expiry_s_text(
    short_ask_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(short_ask_stack, uniq)
    expired = "nobody answered before the question expired"
    number = await sent_turn(api, session_id, steps([_SIGNIN_ASK, _login_failed(expired)]))
    await event(api, session_id, "ask.expired", deadline=SESSION_DEADLINE * 2)

    await turn_ended(api, session_id, number)
    (ended,) = await written_down(engine_home(short_ask_stack, session_id), "requests", 1)
    assert ended["end"]["outcome"] == "expired"
    assert (await kind_events(api, session_id, number))[0] == ("error", {"code": "login_failed", "message": expired})
    await close(api, session_id)


@pytest.mark.parametrize(
    "message",
    [
        "the sign-in process ended (1): invalid code",
        "the sign-in process printed no address within TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS (60)",
        "the sign-in process did not end within TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS (60)",
        "the sign-in process ended before the code arrived (0)",
        "the sign-in status read printed no readable status (1)",
    ],
)
async def test_a_failed_sign_in_is_the_turn_s_login_failed_with_its_whole_text_and_the_session_stays_up(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], message: str
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await played(api, session_id, [_login_failed(message)])

    assert await kind_events(api, session_id, number) == [
        ("error", {"code": "login_failed", "message": message}),
        ("usage", {"input_tokens": None, "output_tokens": None, "cost_usd": None}),
    ]
    await state(api, session_id, "idle")
    await close(api, session_id)
