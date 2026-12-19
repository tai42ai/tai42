"""A session given a folder and a connection answers a channel's participant from the folder, through the seams alone.

A person opens a session of the fake kind and puts a folder into its workspace at the kind's ``skills_path``, read from
the kinds listing. The session's engine asks the person to connect the fake channel item's connector, and the connect
completes the ask through its link. With the connection made, the person routes the recording channel to that session
through the routes door, and a participant's message on the channel reaches the session and is answered from the
folder's content.
"""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Callable
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from tai42_e2e.channel_recordings import post_channel_message, recording_route, wait_channel_acts
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.manifests import CHANNEL_CONNECTOR
from tai42_e2e.session_log import event, turn_reply
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL
from tai42_e2e_kinds.engine import READ_FILE_PREFIX
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "kind:channels:recording",
    "setting:agent-kind:e2e-fake-kind",
    "store:redis",
    "setting:conversations:redis",
)

#: The fake channel item's connector's one way, and its secret field.
_CHANNEL_WAY = "account"
_CHANNEL_FIELD = "account_token"


async def _put_folder(api: ApiClient, session_id: str, folder: str, files: dict[str, bytes]) -> None:
    """Put ``files`` into the session's workspace as the folder ``folder``, one tar stream through the files door."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    put = await api.request_raw(
        "PUT",
        f"/api/sessions/{session_id}/files/{folder}",
        content=stream.getvalue(),
        headers={"Content-Type": "application/x-tar"},
    )
    assert put.status_code == 200, put.text


async def test_a_session_given_a_folder_and_a_connection_answers_a_channel_message_from_the_folder(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    skills_path = (await listed_rows(api, "/api/agent-kinds"))[FAKE_KIND]["skills_path"]
    script = {
        "call_tool": "connection_request",
        "call_arguments": {"connector_id": CHANNEL_CONNECTOR},
        "answer_named_file": True,
    }
    session_id = await opened(api, await template(api, uniq, tools=["connection_request"], kind_settings=script))
    folder = f"{skills_path}/{uniq('skill')}"
    knowledge = uniq("the-line-answers")
    await _put_folder(api, session_id, folder, {"SKILL.md": knowledge.encode()})

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "connect"})
    link = urlsplit((await event(api, session_id, "ask"))["data"]["url"])
    connector = unquote(link.path.rsplit("/", 1)[1])
    (ask_id,) = parse_qs(link.query)["ask"]
    made = await api.post(
        "/api/connections/start",
        json={"connector_id": connector, "way": _CHANNEL_WAY, "fields": {_CHANNEL_FIELD: uniq("token")}, "ask": ask_id},
    )
    assert connector == CHANNEL_CONNECTOR
    connected = json.loads(await turn_reply(api, session_id))
    assert connected == {"ok": True, "result": {"connection_id": made["connection_id"]}, "error": None}

    identity, sender = uniq("line"), uniq("sender")
    async with recording_route(
        api,
        uniq("route-acceptance").replace("_", "-"),
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="session",
        target_name=session_id,
        runs_as=key.key_id,
    ):
        question = f"{READ_FILE_PREFIX}{folder}/SKILL.md"
        await post_channel_message(
            stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text=question
        )
        (answered,) = await wait_channel_acts(stack, sender, "notify")

    assert answered["message"] == knowledge
    await close(api, session_id)
