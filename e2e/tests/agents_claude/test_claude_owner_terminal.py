"""The owner terminal of a ``claude_code`` session on the holder's side, its engine and Claude Code real and its model
scripted: a template that asks for the terminal on a session whose sign-in is not the Claude sign-in, a connection's
or the deployment's credential, has its turn's ``remote_control_refused`` with the engine's whole text, the turn going
on, a template that does not ask has no such error, and Claude Code's own refusal at a Claude sign-in's connect the
turn's ``remote_control_refused`` with its whole text, the turn going on; a rewind starts no terminal, and the next
message does. The kind's text where Claude Code does not answer the start within the deadline is no outside act's:
Claude Code answers it at once, and the plugin's unit tests hold it."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, person
from tai42_e2e.signin_fallback import fallback_credential
from tai42_e2e.stack import TaiStack

from ._claude_conversation import CHECKPOINTS, rewound, said
from ._claude_support import (
    DONE,
    SCRIPTED_LEG,
    claude_code_pids,
    claude_session,
    kind_events,
    login_connected,
    place_login,
    ran_turn,
    sent_turn,
    turn_ended,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]

_NEEDS_SIGNIN = (
    "the owner terminal needs the Claude sign-in; this session runs on API key (Remote Control needs the full "
    "login): connect claude_code with the Claude sign-in"
)
_DEPLOYMENT_NEEDS_SIGNIN = (
    "the owner terminal needs the Claude sign-in; this session runs on the deployment's credential: connect "
    "claude_code with the Claude sign-in"
)
_ASKS = {"remote_control": {"enabled": True}}

#: Claude Code's own refusal of Remote Control on a session whose model is the set's scripted one.
_REFUSED_BY_CLAUDE_CODE = (
    "Remote Control is only available when using Claude via api.anthropic.com. ANTHROPIC_BASE_URL is set and does "
    "not point at api.anthropic.com, so this session is using a custom endpoint — unset it (or run in a shell "
    "without it) to use Remote Control."
)


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_terminal_asked_for_on_an_api_key_is_the_turn_s_error_with_its_text_and_the_turn_goes_on(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], enabled: bool
) -> None:
    llm_stub.script([DONE])
    settings = {"remote_control": {"enabled": enabled}}
    api, session_id, number = await ran_turn(claude_agent_stack, uniq, kind_settings=settings)

    events = await kind_events(api, session_id, number)
    refused = ("error", {"code": "remote_control_refused", "message": _NEEDS_SIGNIN})
    assert (refused in events) is enabled
    assert events[-2] == ("message.final", {"text": "done", "structured": None})
    await state(api, session_id, "idle")
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_terminal_asked_for_on_the_deployment_s_credential_is_the_turn_s_error_with_its_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    credential = fallback_credential("api_key", {"anthropic_api_key": "acme"})
    llm_stub.script([DONE])
    with deployment_settings(claude_agent_stack, {"TAI_AGENTS_CLAUDE_DEPLOYMENT_CREDENTIAL": credential}):
        api = person(claude_agent_stack, uniq)
        session_id = await claude_session(api, uniq, kind_settings=_ASKS)
        number = await sent_turn(api, session_id, "hello")
        await turn_ended(api, session_id, number)

        events = await kind_events(api, session_id, number)
        assert ("error", {"code": "remote_control_refused", "message": _DEPLOYMENT_NEEDS_SIGNIN}) in events
        assert events[-2] == ("message.final", {"text": "done", "structured": None})
        await close(api, session_id)


async def test_a_terminal_claude_code_refuses_at_a_login_s_connect_is_the_turn_s_error_and_the_turn_goes_on(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE])
    api = await login_connected(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq, kind_settings=_ASKS)
    place_login(claude_agent_stack, session_id)
    number = await sent_turn(api, session_id, "hello")
    await turn_ended(api, session_id, number)

    events = await kind_events(api, session_id, number)
    refused = [data for name, data in events if name == "error"]
    assert refused == [{"code": "remote_control_refused", "message": _REFUSED_BY_CLAUDE_CODE}]
    assert events[-2] == ("message.final", {"text": "done", "structured": None})
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_rewind_on_a_login_starts_no_terminal_and_the_next_message_does(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await login_connected(stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=True, kind_settings={**_ASKS, **CHECKPOINTS})
    place_login(stack, session_id)
    await said(api, llm_stub, session_id, "one", "two")

    assert await rewound(api, session_id, 2) is True
    assert claude_code_pids(stack, session_id) == []
    llm_stub.script([DONE])
    number = await sent_turn(api, session_id, "three")
    await turn_ended(api, session_id, number)
    # A terminal the rewind started would have been refused too, and the engine, still up, says it on this turn.
    refused = [data for name, data in await kind_events(api, session_id, number) if name == "error"]
    assert refused == [{"code": "remote_control_refused", "message": _REFUSED_BY_CLAUDE_CODE}]
    await close(api, session_id)
