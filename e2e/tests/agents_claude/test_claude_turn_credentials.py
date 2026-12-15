"""The credentials of each ``claude_code`` turn on the holder's side: each way's files and nothing else, the files of
a way the connection left swept at the next turn, a changed value and a changed option handed with the next turn, and
a credential that no longer resolves refusing the turn before it starts."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.connections import start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import close, event, event_names, opened, person, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.scripted_engine.wire import credentials

from ._claude_support import (
    CLAUDE_CODE,
    PLAYS_EACH_INPUT,
    SANDBOX_HOME,
    WAY_FIELDS,
    engine_home,
    play,
    played,
    written_down,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: The service account's key file, by its path in the engine's credentials folder and as the engine reads it.
_KEY_FILE = f"{credentials.KEY_FILES_FOLDER}/GOOGLE_APPLICATION_CREDENTIALS"
_KEY_FILE_PATH = f"{SANDBOX_HOME}/.tai42/{credentials.CREDENTIALS_DIRECTORY}/{_KEY_FILE}"

#: The files each way places, by their path in the engine's credentials folder.
_WAY_FILES = {
    "api_key": {"ANTHROPIC_API_KEY": "acme"},
    "bedrock_aws_keys": {
        "AWS_ACCESS_KEY_ID": "acme-id",
        "AWS_SECRET_ACCESS_KEY": "acme-secret",
        "AWS_REGION": "eu-west-1",
        "CLAUDE_CODE_USE_BEDROCK": "1",
    },
    "vertex_service_account": {
        "GOOGLE_APPLICATION_CREDENTIALS": _KEY_FILE_PATH,
        _KEY_FILE: '{"type": "service_account"}',
        "ANTHROPIC_VERTEX_PROJECT_ID": "acme-project",
        "CLOUD_ML_REGION": "global",
        "CLAUDE_CODE_USE_VERTEX": "1",
    },
    "foundry_gateway": {
        "ANTHROPIC_FOUNDRY_BASE_URL": "https://gateway.acme.test/models",
        "CLAUDE_CODE_USE_FOUNDRY": "1",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH": "1",
    },
}


async def _connected_session(
    stack: TaiStack, uniq: Callable[[str], str], way: str, **fields: Any
) -> tuple[ApiClient, str, str, str]:
    """A person connected by ``way``, and their session of a template of ``fields`` on the engine that plays each
    input: the person's client, the connection's id, the template's and the session's."""
    api = person(stack, uniq)
    connection = await start_connect(api, CLAUDE_CODE, way=way, fields=WAY_FIELDS[way])
    play(stack, PLAYS_EACH_INPUT)
    agent = await template(api, uniq, kind=CLAUDE_CODE, **fields)
    return api, str(connection["connection_id"]), agent, await opened(api, agent)


@pytest.mark.parametrize("way", list(_WAY_FILES))
async def test_a_turn_places_its_way_s_files_and_nothing_else(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], way: str
) -> None:
    api, _, _, session_id = await _connected_session(claude_agent_stack, uniq, way)
    await played(api, session_id)

    (handed,) = await written_down(engine_home(claude_agent_stack, session_id), "credentials", 1)
    assert handed["files"] == _WAY_FILES[way]
    assert handed["frame"]["signin"]["way"] == way
    assert set(handed["frame"]["secret"]) <= set(handed["files"])
    await close(api, session_id)


async def test_the_files_of_a_way_the_connection_left_are_swept_at_the_next_turn(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, connection, _, session_id = await _connected_session(claude_agent_stack, uniq, "api_key", keep_running=True)
    await played(api, session_id)
    moved = {"way": "bedrock_aws_keys", "fields": WAY_FIELDS["bedrock_aws_keys"]}
    await api.post(f"/api/connections/{connection}/reconnect", json=moved)
    await played(api, session_id)

    first, second = await written_down(engine_home(claude_agent_stack, session_id), "credentials", 2)
    assert first["files"] == _WAY_FILES["api_key"]
    assert second["files"] == _WAY_FILES["bedrock_aws_keys"]
    assert second["frame"]["signin"]["way"] == "bedrock_aws_keys"
    await close(api, session_id)


async def test_a_changed_value_reaches_the_engine_with_the_next_turn(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, connection, _, session_id = await _connected_session(claude_agent_stack, uniq, "api_key", keep_running=True)
    await played(api, session_id)
    await api.post(f"/api/connections/{connection}/reconnect", json={"fields": {"anthropic_api_key": "acme-new"}})
    await played(api, session_id)

    first, second = await written_down(engine_home(claude_agent_stack, session_id), "credentials", 2)
    assert (first["files"], second["files"]) == ({"ANTHROPIC_API_KEY": "acme"}, {"ANTHROPIC_API_KEY": "acme-new"})
    assert first["engine_id"] == second["engine_id"]
    await close(api, session_id)


async def test_a_changed_option_reaches_the_engine_with_the_next_turn(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    settings = {"permission_mode": "default"}
    api, _, agent, session_id = await _connected_session(
        claude_agent_stack, uniq, "api_key", keep_running=True, kind_settings=settings
    )
    await played(api, session_id)
    moved = {"kind": CLAUDE_CODE, "instructions": "Answer in one line.", "kind_settings": {"permission_mode": "plan"}}
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    await played(api, session_id)

    first, second = await written_down(engine_home(claude_agent_stack, session_id), "credentials", 2)
    assert (first["frame"]["options"]["permission_mode"], second["frame"]["options"]["permission_mode"]) == (
        "default",
        "plan",
    )
    await close(api, session_id)


async def test_a_credential_that_no_longer_resolves_refuses_the_turn_before_it_starts(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, connection, _, session_id = await _connected_session(claude_agent_stack, uniq, "api_key")
    await api.delete(f"/api/connections/{connection}")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"})

    refusal = await event(api, session_id, "error")
    assert (refusal["turn"], refusal["data"]["code"]) == (0, "credential_unresolved")
    await state(api, session_id, "idle")
    assert "turn.started" not in await event_names(api, session_id)
    assert not (engine_home(claude_agent_stack, session_id) / "turns").exists()
    await close(api, session_id)
