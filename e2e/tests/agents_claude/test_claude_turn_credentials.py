"""The credentials of each ``claude_code`` turn on the holder's side, its engine and Claude Code real and its model
scripted: each way's files and nothing else, the files of a way the connection left swept at the next turn, a
changed value and a changed option reaching Claude Code with the next turn, and a credential that no longer resolves
refusing the turn before it starts."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.connections import start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import close, event, event_names, events, opened, person, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.scripted_engine.wire import credentials

from ._claude_support import CLAUDE_CODE, WAY_FIELDS, engine_home, sent_turn, session_home, turn_ended

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: The service account's key file, by its path in the engine's credentials folder.
_KEY_FILE = f"{credentials.KEY_FILES_FOLDER}/GOOGLE_APPLICATION_CREDENTIALS"

#: The ways a case connects by, each the fields beside its gateway's address, which is the scripted model's.
_GATEWAY_FIELDS = {
    "bedrock_gateway": "anthropic_bedrock_base_url",
    "foundry_gateway": "anthropic_foundry_base_url",
}


def _fields(way: str, stub: LlmStub) -> dict[str, str]:
    """The fields of a connection by ``way``, a gateway's address the scripted model's."""
    address = {_GATEWAY_FIELDS[way]: stub.root_url} if way in _GATEWAY_FIELDS else {}
    return {**WAY_FIELDS[way], **address}


def _way_files(way: str, stub: LlmStub, home: Path) -> dict[str, str]:
    """The files ``way`` places, by their path in the engine's credentials folder, under the session's ``home``."""
    key_file = home / ".tai42" / credentials.CREDENTIALS_DIRECTORY / _KEY_FILE
    return {
        "api_key": {"ANTHROPIC_API_KEY": "acme"},
        "bedrock_gateway": {
            "ANTHROPIC_BEDROCK_BASE_URL": stub.root_url,
            "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
            "CLAUDE_CODE_USE_BEDROCK": "1",
        },
        "vertex_service_account": {
            "GOOGLE_APPLICATION_CREDENTIALS": str(key_file),
            _KEY_FILE: '{"type": "service_account"}',
            "ANTHROPIC_VERTEX_PROJECT_ID": "acme-project",
            "CLOUD_ML_REGION": "global",
            "CLAUDE_CODE_USE_VERTEX": "1",
        },
        "foundry_gateway": {
            "ANTHROPIC_FOUNDRY_BASE_URL": stub.root_url,
            "CLAUDE_CODE_SKIP_FOUNDRY_AUTH": "1",
            "CLAUDE_CODE_USE_FOUNDRY": "1",
        },
    }[way]


def _placed(home: Path) -> dict[str, str]:
    """The files of the engine's credentials folder under the session's ``home``, by their path there."""
    folder = home / ".tai42" / credentials.CREDENTIALS_DIRECTORY
    return {
        str(path.relative_to(folder)): path.read_text(encoding="utf-8") for path in folder.rglob("*") if path.is_file()
    }


async def _connected_session(
    stack: TaiStack, stub: LlmStub, uniq: Callable[[str], str], way: str, **fields: Any
) -> tuple[ApiClient, str, str, str]:
    """A person connected by ``way``, and their session of a template of ``fields`` that keeps its engine running:
    the person's client, the connection's id, the template's and the session's."""
    api = person(stack, uniq)
    connection = await start_connect(api, CLAUDE_CODE, way=way, fields=_fields(way, stub))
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


@pytest.mark.parametrize("way", ["api_key", "bedrock_gateway", "vertex_service_account", "foundry_gateway"])
async def test_a_turn_places_its_way_s_files_and_nothing_else(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], way: str
) -> None:
    llm_stub.script([{"content": "done"}])
    api, _, _, session_id = await _connected_session(claude_agent_stack, llm_stub, uniq, way)
    await _ran(api, session_id)

    home = session_home(claude_agent_stack, session_id)
    assert _placed(home) == _way_files(way, llm_stub, home)
    await close(api, session_id)


async def test_the_files_of_a_way_the_connection_left_are_swept_at_the_next_turn(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "done"}, {"content": "done"}])
    api, connection, _, session_id = await _connected_session(claude_agent_stack, llm_stub, uniq, "api_key")
    home = session_home(claude_agent_stack, session_id)
    await _ran(api, session_id)
    first = _placed(home)
    moved = {"way": "bedrock_gateway", "fields": _fields("bedrock_gateway", llm_stub)}
    await api.post(f"/api/connections/{connection}/reconnect", json=moved)
    await _ran(api, session_id)

    assert first == _way_files("api_key", llm_stub, home)
    assert _placed(home) == _way_files("bedrock_gateway", llm_stub, home)
    await close(api, session_id)


async def test_a_changed_value_reaches_the_engine_with_the_next_turn_in_the_same_life(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "done"}, {"content": "done"}])
    api, connection, _, session_id = await _connected_session(claude_agent_stack, llm_stub, uniq, "api_key")
    home = session_home(claude_agent_stack, session_id)
    await _ran(api, session_id)
    first = _placed(home)
    await api.post(f"/api/connections/{connection}/reconnect", json={"fields": {"anthropic_api_key": "acme-new"}})
    await _ran(api, session_id)

    assert (first, _placed(home)) == ({"ANTHROPIC_API_KEY": "acme"}, {"ANTHROPIC_API_KEY": "acme-new"})
    first_life, second_life = await _lives(api, session_id)
    assert first_life == second_life
    await close(api, session_id)


async def test_a_changed_option_reaches_claude_code_with_the_next_turn(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "done"}, {"content": "done"}])
    settings = {"permission_mode": "default"}
    api, _, agent, session_id = await _connected_session(
        claude_agent_stack, llm_stub, uniq, "api_key", kind_settings=settings
    )
    await _ran(api, session_id)
    moved = {"kind": CLAUDE_CODE, "instructions": "Answer in one line.", "kind_settings": {"permission_mode": "plan"}}
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    await _ran(api, session_id)

    (transcript,) = (session_home(claude_agent_stack, session_id) / ".claude" / "projects").glob("*/*.jsonl")
    entries = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
    assert [entry["permissionMode"] for entry in entries if entry["type"] == "user"] == ["default", "plan"]
    await close(api, session_id)


async def test_a_credential_that_no_longer_resolves_refuses_the_turn_before_it_starts(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, connection, _, session_id = await _connected_session(claude_agent_stack, llm_stub, uniq, "api_key")
    await api.delete(f"/api/connections/{connection}")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"})

    refusal = await event(api, session_id, "error")
    assert (refusal["turn"], refusal["data"]["code"]) == (0, "credential_unresolved")
    await state(api, session_id, "idle")
    assert "turn.started" not in await event_names(api, session_id)
    assert llm_stub.message_turns == []
    assert not (engine_home(claude_agent_stack, session_id) / credentials.CREDENTIALS_DIRECTORY).exists()
    await close(api, session_id)
