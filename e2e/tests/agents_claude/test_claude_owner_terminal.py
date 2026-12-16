"""The owner terminal of a ``claude_code`` session on the holder's side, its engine and Claude Code real and its model
scripted: a template that asks for the terminal on a session whose sign-in is not the Claude sign-in, a connection's
or the deployment's credential, has its turn's ``remote_control_refused`` with the engine's whole text, the turn going
on, and a template that does not ask has no such error. The refusals Claude Code itself gives (an organization without
Remote Control, a start it never answers) need the Claude sign-in and its service: states only the scripted engine
reaches."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import close, person, state
from tai42_e2e.stack import TaiStack

from ._claude_support import DONE, claude_session, kind_events, played, playing, ran_turn, sent_turn, turn_ended

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_NEEDS_SIGNIN = (
    "the owner terminal needs the Claude sign-in; this session runs on API key (Remote Control needs the full "
    "login): connect claude_code with the Claude sign-in"
)
_DEPLOYMENT_NEEDS_SIGNIN = (
    "the owner terminal needs the Claude sign-in; this session runs on the deployment's credential: connect "
    "claude_code with the Claude sign-in"
)
_ASKS = {"remote_control": {"enabled": True}}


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
    credential = json.dumps({"way": "api_key", "fields": {"anthropic_api_key": "acme"}})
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


@pytest.mark.parametrize(
    "message",
    [
        "Remote Control is not enabled for this organization",
        "the engine did not answer the owner terminal's start within TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS (60)",
    ],
)
async def test_a_terminal_claude_code_refused_is_the_turn_s_error_with_its_text_and_the_turn_goes_on(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], message: str
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, kind_settings=_ASKS)
    refused = {"code": "remote_control_refused", "message": message}
    turn = [{"event": "error", "data": refused}, {"event": "message.final", "data": {"text": "answered"}}]
    number = await played(api, session_id, turn)

    assert await kind_events(api, session_id, number) == [
        ("error", refused),
        ("message.final", {"text": "answered", "structured": None}),
        ("usage", {"input_tokens": None, "output_tokens": None, "cost_usd": None}),
    ]
    await state(api, session_id, "idle")
    await close(api, session_id)
