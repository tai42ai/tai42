"""The owner terminal of a ``claude_code`` session on the holder's side: the session's id as the ``start`` frame's
``remote_control`` where the template asks for the terminal and none where it does not, and the engine's refusal to
start it the turn's ``remote_control_refused`` with its whole text, the turn going on."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.session_driving import close, state
from tai42_e2e.stack import TaiStack

from ._claude_support import (
    ENGINE_SCRIPTS,
    claude_session,
    engine_home,
    kind_events,
    play,
    played,
    playing,
    signed_in,
    starts,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_start_frame_names_the_session_for_the_terminal_where_the_template_asks_for_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], enabled: bool
) -> None:
    api = await signed_in(claude_agent_stack, uniq)
    play(claude_agent_stack, ENGINE_SCRIPTS / "stays_up.py")
    settings = {"remote_control": {"enabled": enabled}}
    session_id = await claude_session(api, uniq, keep_running=True, kind_settings=settings)

    (start,) = await starts(engine_home(claude_agent_stack, session_id), 1)
    assert start["remote_control"] == (session_id if enabled else None)
    assert "extra_args" not in start["options"]
    await close(api, session_id)


@pytest.mark.parametrize(
    "message",
    [
        "Remote Control is not enabled for this organization",
        "the owner terminal needs the Claude sign-in; this session runs on API key (Remote Control needs the full "
        "login): connect claude_code with the Claude sign-in",
        "the owner terminal needs the Claude sign-in; this session runs on the deployment's credential: connect "
        "claude_code with the Claude sign-in",
        "the engine did not answer the owner terminal's start within TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS (60)",
    ],
)
async def test_a_terminal_the_engine_could_not_start_is_the_turn_s_error_with_its_text_and_the_turn_goes_on(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], message: str
) -> None:
    settings = {"remote_control": {"enabled": True}}
    api, session_id = await playing(claude_agent_stack, uniq, kind_settings=settings)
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
