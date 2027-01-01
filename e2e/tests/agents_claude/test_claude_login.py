"""The Claude sign-in of a ``claude_code`` turn, its engine and the binary's own ``claude auth`` real, every call to a
vendor's host refused by the set's proxy: the binary's address asked about as a ``text`` ask, plain out of the
hyperlink the home's settings force, a full-form code whose exchange is refused ending the process ``1``, and each
other end of the sign-in the turn's ``login_failed`` with its whole text, the ask's own end — its withdrawal, its
expiry — among them. A turn whose model call is refused as ``authentication_failed`` ends with the binary's text,
and the next turn asks.

States no outside act reaches, left to the plugin's unit tests: a sign-in process that prints no address within the
deadline (the binary prints it at its start), and a status read that prints no readable status (the binary always
prints its status object)."""

from __future__ import annotations

import os
import re
import signal
from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import AUTHENTICATION_REFUSAL, LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event, events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for

from ._claude_support import (
    DONE,
    EXEC_DEADLINE_SECONDS,
    EXEC_DEADLINE_SETTING,
    SCRIPTED_LEG,
    claude_session,
    force_hyperlinks,
    kind_events,
    login_connected,
    place_login,
    sent_turn,
    session_processes,
    turn_ended,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]

#: The engine's question for the sign-in's code, around the address the binary printed.
_SIGNIN_QUESTION = re.compile(
    r"Sign in to Claude for this session\. Open (?P<address>\S+) in your browser, sign in with your Claude "
    r"subscription, and paste here the code the page shows\. The code is used once; the sign-in stays on this "
    r"session's private disk and the platform never reads it\."
)

#: How the binary's sign-in address begins.
_ADDRESS_START = "https://claude.ai/oauth/authorize?"

#: A code of the full form, whose exchange the set's proxy refuses.
_FULL_CODE = "acme-code#acme-state"

#: The binary's text where the code's exchange was refused at the proxy.
_EXCHANGE_REFUSED = "Couldn't log in: proxy refused the connection"

#: The binary's text for a code without the ``#``, which it refuses itself, waiting on.
_NOT_FULL_CODE = "That doesn't look like the full code. Copy all of it, including the # in the middle."

#: The binary's text for a model call the service refused as an authentication failure.
_AUTHENTICATION_FAILED = f"Failed to authenticate. API Error: 401 {AUTHENTICATION_REFUSAL}"


async def _login_session(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[ApiClient, str]:
    """A person connected by the Claude sign-in, and an opened session of theirs whose home forces hyperlinks."""
    api = await login_connected(stack, uniq)
    session_id = await claude_session(api, uniq)
    force_hyperlinks(stack, session_id)
    return api, session_id


async def _asked(api: ApiClient, session_id: str, turn: int) -> dict[str, object]:
    """The sign-in's ask of turn ``turn``, once raised."""
    raised = await event(api, session_id, "ask")
    assert raised["turn"] == turn
    return raised["data"]


def _sign_in_process(stack: TaiStack, session_id: str) -> int | None:
    """The pid of the session's ``claude auth login`` process, ``None`` while none runs."""
    found = [pid for pid, arguments in session_processes(stack, session_id) if arguments[1:3] == ["auth", "login"]]
    return found[0] if found else None


async def _login_failed(api: ApiClient, session_id: str, turn: int, message: str, llm_stub: LlmStub) -> None:
    """Turn ``turn`` ended on ``login_failed`` with ``message``, its model never asked, and the session idle."""
    await turn_ended(api, session_id, turn)
    assert (await kind_events(api, session_id, turn))[0] == (
        "error",
        {"code": "login_failed", "message": message, "fails_turn": True},
    )
    assert llm_stub.message_turns == []
    await state(api, session_id, "idle")


async def test_the_sign_in_s_ask_carries_the_plain_address_and_a_full_code_s_refused_exchange_ends_it_with_exit_1(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await _login_session(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, "hello")
    asked = await _asked(api, session_id, number)
    question = _SIGNIN_QUESTION.fullmatch(str(asked["question"]))
    assert question is not None, asked
    assert question["address"].startswith(_ADDRESS_START)
    assert "\x1b" not in str(asked["question"])
    assert (asked["answer_format"], asked["on_expiry"]) == ("text", "resume")
    await state(api, session_id, "waiting")
    await api.post(f"/api/interactions/{asked['ask_id']}/answer", json={"answer": _FULL_CODE})

    await _login_failed(api, session_id, number, f"the sign-in process ended (1): {_EXCHANGE_REFUSED}", llm_stub)
    await close(api, session_id)


async def test_a_sign_in_the_person_cancels_ends_the_turn_s_login_with_the_withdrawal_s_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await _login_session(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, "hello")
    asked = await _asked(api, session_id, number)
    await api.post(f"/api/interactions/{asked['ask_id']}/cancel")

    await _login_failed(api, session_id, number, "the sign-in was withdrawn (cancelled)", llm_stub)
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_sign_in_nobody_answers_ends_the_turn_s_login_with_the_expiry_s_text(
    short_ask_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await _login_session(short_ask_stack, uniq)
    number = await sent_turn(api, session_id, "hello")
    await event(api, session_id, "ask.expired")

    await _login_failed(api, session_id, number, "nobody answered before the question expired", llm_stub)
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_code_the_binary_refuses_and_waits_on_ends_the_turn_s_login_at_the_deadline_with_its_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    with deployment_settings(claude_agent_stack, {EXEC_DEADLINE_SETTING: str(EXEC_DEADLINE_SECONDS)}):
        api, session_id = await _login_session(claude_agent_stack, uniq)
        number = await sent_turn(api, session_id, "hello")
        asked = await _asked(api, session_id, number)
        await api.post(f"/api/interactions/{asked['ask_id']}/answer", json={"answer": "acme-code"})

        did_not_end = f"the sign-in process did not end within {EXEC_DEADLINE_SETTING} ({EXEC_DEADLINE_SECONDS})"
        await _login_failed(api, session_id, number, f"{did_not_end}: {_NOT_FULL_CODE}", llm_stub)
        await close(api, session_id)


@pytest.mark.parametrize("end", ["answer", "cancel"])
async def test_a_sign_in_process_ended_before_the_answer_meets_the_answer_or_cancel_with_the_early_exit_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], end: str
) -> None:
    await _sign_in_ended_before_the_answer(claude_agent_stack, llm_stub, uniq, end)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_sign_in_process_ended_before_the_answer_meets_the_expiry_with_the_early_exit_text(
    short_ask_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    await _sign_in_ended_before_the_answer(short_ask_stack, llm_stub, uniq, "expiry")


async def _sign_in_ended_before_the_answer(
    stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], end: str
) -> None:
    """Kill the sign-in process its ask is raised for, then meet the ask with ``end``: the turn fails with the
    process's early exit."""
    api, session_id = await _login_session(stack, uniq)
    number = await sent_turn(api, session_id, "hello")
    asked = await _asked(api, session_id, number)
    process = wait_for(
        lambda: _sign_in_process(stack, session_id),
        deadline=SESSION_DEADLINE,
        message=f"session {session_id} runs no sign-in process",
    )
    os.kill(process, signal.SIGKILL)
    wait_for(
        lambda: _sign_in_process(stack, session_id) is None,
        deadline=SESSION_DEADLINE,
        message=f"the sign-in process of session {session_id} never ended",
    )
    if end == "answer":
        await api.post(f"/api/interactions/{asked['ask_id']}/answer", json={"answer": _FULL_CODE})
    elif end == "cancel":
        await api.post(f"/api/interactions/{asked['ask_id']}/cancel")

    ended_first = f"the sign-in process ended before the code arrived (-{signal.SIGKILL.value})"
    await _login_failed(api, session_id, number, ended_first, llm_stub)
    await close(api, session_id)


async def test_a_model_call_refused_as_authentication_failed_ends_the_turn_with_the_binary_s_text_and_the_next_asks(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await _login_session(claude_agent_stack, uniq)
    place_login(claude_agent_stack, session_id)
    llm_stub.refuse_authentication()
    first = await sent_turn(api, session_id, "hello")
    await turn_ended(api, session_id, first)
    assert await kind_events(api, session_id, first) == [
        ("error", {"code": "engine_result_error", "message": _AUTHENTICATION_FAILED, "fails_turn": True}),
        ("usage", {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}),
    ]
    assert await events_named(api, session_id, "ask") == []

    llm_stub.reset()
    llm_stub.script([DONE])
    second = await sent_turn(api, session_id, "again")
    asked = await _asked(api, session_id, second)
    await api.post(f"/api/interactions/{asked['ask_id']}/cancel")
    await turn_ended(api, session_id, second)
    await close(api, session_id)
