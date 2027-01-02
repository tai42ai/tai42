"""The credentials of each ``claude_code`` turn on the holder's side, its engine and Claude Code real and its model
scripted: a turn's way's files and nothing else, those of a way the connection left swept at the next turn, a
changed value and a changed option reaching Claude Code with the next turn, and a credential that no longer resolves
refusing the turn before it starts. A turn runs under a way the scripted model serves alone; what a provider or a
gateway way places and Claude Code is started with under it are the plugin's unit tests'."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.claude_code_transcript import transcript_entries
from tai42_e2e.connections import start_connect
from tai42_e2e.engine_code import credentials
from tai42_e2e.engine_home_files import transcripts
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_log import event, event_names, events
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

from ._claude_support import (
    CLAUDE_CODE,
    SCRIPTED_LEG,
    WAY_FIELDS,
    engine_home,
    sent_turn,
    turn_ended,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]

#: The files each way a case connects by places, by their path in the engine's credentials folder.
_WAY_FILES = {
    "api_key": {"ANTHROPIC_API_KEY": "acme"},
    "auth_token": {"ANTHROPIC_AUTH_TOKEN": "acme"},
}


def _placed(engine: Path) -> dict[str, str]:
    """The files of the credentials folder under the engine's home ``engine``, by their path there."""
    folder = engine / credentials.CREDENTIALS_DIRECTORY
    return {
        str(path.relative_to(folder)): path.read_text(encoding="utf-8") for path in folder.rglob("*") if path.is_file()
    }


async def _connected_session(
    stack: TaiStack, uniq: Callable[[str], str], way: str, **fields: Any
) -> tuple[ApiClient, str, str, str]:
    """A person connected by ``way``, and their session of a template of ``fields`` that keeps its engine running:
    the person's client, the connection's id, the template's and the session's."""
    api = person(stack, uniq)
    connection = await start_connect(api, CLAUDE_CODE, way=way, fields=WAY_FIELDS[way])
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True, **fields)
    return api, str(connection["connection_id"]), agent, await opened(api, agent)


async def _ran(api: ApiClient, session_id: str) -> int:
    """Run one turn to its end; its number."""
    number = await sent_turn(api, session_id, "hello")
    await turn_ended(api, session_id, number)
    return number


async def _lives(api: ApiClient, session_id: str) -> list[str]:
    """The engine's life of each turn's final, in the turns' order."""
    return [
        str(frame["frame_id"]).rpartition("/")[0]
        for frame in await events(api, session_id)
        if frame["event"] == "message.final"
    ]


async def test_the_files_of_a_way_the_connection_left_are_swept_at_the_next_turn(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "done"}, {"content": "done"}])
    api, connection, _, session_id = await _connected_session(claude_agent_stack, uniq, "api_key")
    engine = engine_home(claude_agent_stack, session_id)
    await _ran(api, session_id)
    first = _placed(engine)
    moved = {"way": "auth_token", "fields": WAY_FIELDS["auth_token"]}
    await api.post(f"/api/connections/{connection}/reconnect", json=moved)
    await _ran(api, session_id)

    assert first == _WAY_FILES["api_key"]
    assert _placed(engine) == _WAY_FILES["auth_token"]
    await close(api, session_id)


async def test_a_changed_value_reaches_the_engine_with_the_next_turn_in_the_same_life(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "done"}, {"content": "done"}])
    api, connection, _, session_id = await _connected_session(claude_agent_stack, uniq, "api_key")
    engine = engine_home(claude_agent_stack, session_id)
    await _ran(api, session_id)
    first = _placed(engine)
    await api.post(f"/api/connections/{connection}/reconnect", json={"fields": {"anthropic_api_key": "acme-new"}})
    await _ran(api, session_id)

    assert (first, _placed(engine)) == ({"ANTHROPIC_API_KEY": "acme"}, {"ANTHROPIC_API_KEY": "acme-new"})
    first_life, second_life = await _lives(api, session_id)
    assert first_life == second_life
    await close(api, session_id)


async def test_a_changed_option_reaches_claude_code_with_the_next_turn(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "done"}, {"content": "done"}])
    settings = {"permission_mode": "default"}
    api, _, agent, session_id = await _connected_session(claude_agent_stack, uniq, "api_key", kind_settings=settings)
    await _ran(api, session_id)
    moved = {"kind": CLAUDE_CODE, "instructions": "Answer in one line.", "kind_settings": {"permission_mode": "plan"}}
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    await _ran(api, session_id)

    (transcript,) = transcripts(engine_home(claude_agent_stack, session_id))
    assert [entry["permissionMode"] for entry in transcript_entries(transcript) if entry["type"] == "user"] == [
        "default",
        "plan",
    ]
    await close(api, session_id)


async def test_a_credential_that_no_longer_resolves_refuses_the_turn_before_it_starts(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, connection, _, session_id = await _connected_session(claude_agent_stack, uniq, "api_key")
    await api.delete(f"/api/connections/{connection}")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"})

    refusal = await event(api, session_id, "error")
    assert (refusal["turn"], refusal["data"]["code"]) == (0, "credential_unresolved")
    await state(api, session_id, "idle")
    assert "turn.started" not in await event_names(api, session_id)
    assert llm_stub.message_turns == []
    assert not (engine_home(claude_agent_stack, session_id) / credentials.CREDENTIALS_DIRECTORY).exists()
    await close(api, session_id)
