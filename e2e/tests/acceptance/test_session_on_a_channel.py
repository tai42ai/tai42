"""A session given a folder and a line answers the line's participant from the folder, through the seams alone.

A person opens a session of the fake kind and puts a folder into its workspace at the kind's ``skills_path``, read from
the kinds listing. The session's engine asks the person to connect the line channel's connector, and the connect
completes the ask through its link: it writes the route that has the line's account answered by the session, run as a
key made for it. A participant's message at the line's door reaches the session and is answered from the folder's
content, from the connection.

A line the person routes to another target already is moved on their word alone, the route keeping its name, its key
and its conversations; one already the session's takes the new connection with no question. One another person routes,
or whose name another route holds, is left as it is, the connection made and the ask open.

A route given to another person reaches the first one's session no more, and with access control off the route the
connect writes carries no key.
"""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from tai42_e2e import Infra, StackConfig, StackResources
from tai42_e2e.booting import boot_stack, connector_keys
from tai42_e2e.channel_doors import taken_at_door
from tai42_e2e.channel_recordings import recording_route, recording_route_body
from tai42_e2e.connections import connections_of, start_connect
from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.manifests import build_ownership_no_accounts_stack
from tai42_e2e.manifests.connectors import fake_item_connector
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.pending_asks import pending_ids
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_log import event, events_named, turn_reply
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e.variants import Variants
from tai42_e2e_fixtures.account_channel import AccountPost, sends_key
from tai42_e2e_fixtures.line_steps import line_identity
from tai42_e2e_fixtures.two_way_steps import account_key
from tai42_e2e_kinds.engine import READ_FILE_PREFIX
from tai42_e2e_kinds.names import (
    FAKE_KIND,
    LINE_CHANNEL,
    LINE_CONNECTOR,
    LINE_FIELD,
    LINE_WAY,
    TWO_WAY_CHANNEL,
    TWO_WAY_CHANNEL_CONNECTOR,
    TWO_WAY_CHANNEL_MODULE,
    TWO_WAY_FIELD,
    TWO_WAY_PASTE_WAY,
)

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "kind:channels:e2e-line-channel",
    "kind:channels:e2e-two-way-channel",
    "kind:connectors",
    "mutable",
    "probe-tools",
    "process:restart",
    "setting:ACCESS_CONTROL_ENABLE=false",
    "setting:agent-kind:e2e-fake-kind",
    "setting:router:ownership",
    "store:redis",
    "setting:conversations:redis",
)


def _with_two_way_accounts(res: StackResources, variants: Variants) -> StackConfig:
    base = build_ownership_no_accounts_stack(res, variants)
    two_way = fake_item_connector(TWO_WAY_CHANNEL).model_dump(mode="json", exclude_none=True)
    manifest = {
        **base.manifest,
        "channel_modules": [*base.manifest["channel_modules"], TWO_WAY_CHANNEL_MODULE],
        "connectors": [*base.manifest["connectors"], two_way],
    }
    return replace(base, name="session-on-a-channel", manifest=manifest)


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp) -> Iterator[TaiStack]:
    """The session routes with the administrator's change of an owner and both fixture channels, on a deployment that
    restarts with access control off."""
    yield from boot_stack(
        infra,
        tmp_path_factory.mktemp("session-on-a-channel"),
        _with_two_way_accounts,
        resource_kwargs={"idp_base_url": oauth_idp.base_url, **connector_keys()},
        seed_auth=True,
    )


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


async def _asking_session(api: ApiClient, uniq: Callable[[str], str], connector_id: str = LINE_CONNECTOR) -> str:
    """A session of the caller's whose turn asks for an account of ``connector_id``, and answers an input naming a file
    with the file; its id."""
    script = {
        "call_tool": "connection_request",
        "call_arguments": {"connector_id": connector_id},
        "answer_named_file": True,
    }
    return await opened(api, await template(api, uniq, tools=["connection_request"], kind_settings=script))


async def _asked(api: ApiClient, session_id: str, connector_id: str = LINE_CONNECTOR, *, count: int = 1) -> str:
    """Have the session ask its person for an account, the ``count``-th time; the ask its link names."""
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "connect"})
    link = urlsplit((await event(api, session_id, "ask", count=count))["data"]["url"])
    assert unquote(link.path.rsplit("/", 1)[1]) == connector_id
    (ask_id,) = parse_qs(link.query)["ask"]
    return ask_id


def _connect_for(ask_id: str, line_key: str) -> dict[str, Any]:
    return {"connector_id": LINE_CONNECTOR, "way": LINE_WAY, "fields": {LINE_FIELD: line_key}, "ask": ask_id}


async def _line(api: ApiClient, line_key: str) -> str:
    """The id of the caller's line of ``line_key``, connected with no ask."""
    made = await start_connect(api, LINE_CONNECTOR, way=LINE_WAY, fields={LINE_FIELD: line_key})
    return str(made["connection_id"])


async def _handed_connection(api: ApiClient, session_id: str, *, count: int = 1) -> str:
    """The connection the session's ``count``-th ask was answered with, as its turn tells it."""
    told = json.loads(await turn_reply(api, session_id, count=count))
    connection_id = told["result"]["connection_id"]
    assert told == {"ok": True, "result": {"connection_id": connection_id}, "error": None}
    return connection_id


async def _keys(api: ApiClient) -> dict[str, str]:
    """The description of each key on the caller's keys list, by the key's id."""
    return {row["user_id"]: row["description"] for row in await api.get("/api/auth/tokens-payload")}


async def _knowing(api: ApiClient, uniq: Callable[[str], str], session_id: str) -> tuple[str, str]:
    """Give the session a folder: the message that asks for its content, and the content."""
    skills_path = (await listed_rows(api, "/api/agent-kinds"))[FAKE_KIND]["skills_path"]
    folder, knowledge = f"{skills_path}/{uniq('skill')}", uniq("the-line-answers")
    await _put_folder(api, session_id, folder, {"SKILL.md": knowledge.encode()})
    return f"{READ_FILE_PREFIX}{folder}/SKILL.md", knowledge


async def _taken(stack: TaiStack, uniq: Callable[[str], str], line_key: str, sender: str, text: str) -> None:
    """``sender``'s message ``text`` taken in at the door of the line of ``line_key``."""
    post = AccountPost(account=line_identity(line_key), message_id=uniq("message"), client_address=sender, text=text)
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, post)).ended == "accepted"


async def _sent(stack: TaiStack, sender: str, *, count: int = 1) -> tuple[str, str]:
    """The text of the ``count``-th send to ``sender``, and the connection it went out from."""
    send = (await wait_decoded_records(stack, sends_key(LINE_CONNECTOR, sender), count=count))[count - 1]
    return send["text"], send["connection_id"]


async def _connect_failing(api: ApiClient, ask_id: str, line_key: str) -> None:
    """Connect the line of ``line_key`` for the ask: the ask's step fails, the connection is made, the ask is open."""
    refused = await api.request_raw("POST", "/api/connections/start", json=_connect_for(ask_id, line_key))
    assert refused.status_code == 500, refused.text
    states = {made["account_identity"]: made["state"] for made in await connections_of(api, LINE_CONNECTOR)}
    assert states[line_identity(line_key)] == "connected"
    assert ask_id in await pending_ids(api)


async def test_a_session_given_a_folder_and_a_line_answers_the_line_s_message_from_the_folder(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    session_id = await _asking_session(api, uniq)
    question, knowledge = await _knowing(api, uniq, session_id)
    line_key, sender = uniq("line-key"), uniq("sender")
    account = line_identity(line_key)

    ask_id = await _asked(api, session_id)
    held = await _keys(api)
    made = await api.post("/api/connections/start", json=_connect_for(ask_id, line_key))

    assert (made["account_identity"], made["ask"]) == (account, ask_id)
    assert await _handed_connection(api, session_id) == made["connection_id"]
    name = f"{LINE_CHANNEL}-{account}"
    route = await api.get(f"/api/conversations/{name}")
    assert route["owner"] == key.owner_id
    assert (route["target_kind"], route["target_name"]) == ("session", session_id)
    assert (route["our_identity"], route["connection_id"]) == (account, made["connection_id"])
    assert route["runs_as"].startswith(f"route {name} ")
    # The route's one key is all the act mints.
    assert await _keys(api) == {**held, route["runs_as"]: f"route {name}"}

    await _taken(stack, uniq, line_key, sender, question)
    assert await _sent(stack, sender) == (knowledge, made["connection_id"])

    await api.delete(f"/api/conversations/{name}")
    # The key is the person's to revoke: it outlives its route.
    assert route["runs_as"] in await _keys(api)
    await close(api, session_id)


async def test_a_line_connected_anew_for_the_session_s_next_ask_stays_on_its_route_with_no_question(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    line_key = uniq("line-key")
    first = await _line(api, line_key)
    session_id = await _asking_session(api, uniq)
    ask_id = await _asked(api, session_id)

    remade = await api.post(
        f"/api/connections/{first}/reconnect", json={"fields": {LINE_FIELD: line_key}, "ask": ask_id}
    )

    assert (remade["ask"], remade.get("ask_confirm")) == (ask_id, None)
    assert await _handed_connection(api, session_id) == first
    path = f"/api/conversations/{LINE_CHANNEL}-{line_identity(line_key)}"
    bound = await api.get(path)
    assert (bound["target_name"], bound["connection_id"]) == (session_id, first)

    await api.delete(f"/api/connections/{first}")
    next_ask = await _asked(api, session_id, count=2)
    held = await _keys(api)
    made = await api.post("/api/connections/start", json=_connect_for(next_ask, line_key))

    assert (made["ask"], made.get("ask_confirm")) == (next_ask, None)
    assert await _handed_connection(api, session_id, count=2) == made["connection_id"] != first
    rebound = await api.get(path)
    assert (rebound["target_name"], rebound["connection_id"]) == (session_id, made["connection_id"])
    assert rebound["runs_as"] == bound["runs_as"]
    # A standing route keeps its key: the bind mints none.
    assert await _keys(api) == held

    body = recording_route_body(
        channel=LINE_CHANNEL,
        connection_id=made["connection_id"],
        target_kind="session",
        target_name=session_id,
        runs_as=key.key_id,
    )
    assert (await api.post(path, json=body))["route"]["runs_as"] == key.key_id
    # An edit naming another key revokes none.
    assert bound["runs_as"] in await _keys(api)
    await api.delete(path)
    await close(api, session_id)


@dataclass(frozen=True)
class _Target:
    """What a person's own route of a line answers with: its kind, its name and the programs written against it."""

    kind: str
    name: str
    programs: dict[str, Any] = field(default_factory=dict)


async def _an_agent(api: ApiClient, uniq: Callable[[str], str]) -> _Target:
    return _Target("agent", await template(api, uniq))


async def _another_session(api: ApiClient, uniq: Callable[[str], str]) -> _Target:
    return _Target("session", await opened(api, await template(api, uniq)))


async def _a_tool(api: ApiClient, uniq: Callable[[str], str]) -> _Target:
    programs = {"start_expr": ECHO_START, "cancel_expr": "null", "extras_expr": "{}", "reply_expr": "."}
    return _Target("tool", ECHO_TOOL, {name: {"content": program} for name, program in programs.items()})


@pytest.mark.parametrize("routed_to", [_an_agent, _another_session, _a_tool], ids=["agent", "another-session", "tool"])
async def test_a_line_routed_elsewhere_is_moved_to_the_session_on_its_person_s_word_alone(
    stack: TaiStack,
    uniq: Callable[[str], str],
    routed_to: Callable[[ApiClient, Callable[[str], str]], Awaitable[_Target]],
) -> None:
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    line_key, sender = uniq("line-key"), uniq("sender")
    connection_id = await _line(api, line_key)
    target = await routed_to(api, uniq)
    session_id = await _asking_session(api, uniq)
    question, knowledge = await _knowing(api, uniq, session_id)
    async with recording_route(
        api,
        uniq("own-route").replace("_", "-"),
        channel=LINE_CHANNEL,
        connection_id=connection_id,
        target_kind=target.kind,
        target_name=target.name,
        runs_as=key.key_id,
        **target.programs,
    ) as name:
        await _taken(stack, uniq, line_key, sender, "hello")
        await _sent(stack, sender)
        (thread,) = (await api.get(f"/api/conversations/{name}/threads"))["items"]
        ask_id = await _asked(api, session_id)

        remade = await api.post(
            f"/api/connections/{connection_id}/reconnect", json={"fields": {LINE_FIELD: line_key}, "ask": ask_id}
        )

        asked = f"{line_identity(line_key)} is routed to {target.kind} {target.name}. Move it to this session?"
        assert (remade["connection_id"], remade["ask"], remade["ask_confirm"]) == (connection_id, ask_id, asked)
        unmoved = await api.get(f"/api/conversations/{name}")
        assert (unmoved["target_kind"], unmoved["target_name"]) == (target.kind, target.name)
        assert [program for program in target.programs if unmoved[program] is None] == []
        assert ask_id in await pending_ids(api)

        confirmed = await api.post(f"/api/connections/{connection_id}/confirm-ask", json={"ask": ask_id})

        assert (confirmed["ask"], confirmed.get("ask_confirm")) == (ask_id, None)
        assert await _handed_connection(api, session_id) == connection_id
        moved = await api.get(f"/api/conversations/{name}")
        assert (moved["target_kind"], moved["target_name"]) == ("session", session_id)
        assert (moved["connection_id"], moved["runs_as"]) == (connection_id, key.key_id)
        assert [program for program in target.programs if moved[program] is not None] == []
        (kept,) = (await api.get(f"/api/conversations/{name}/threads"))["items"]
        assert kept["thread_id"] == thread["thread_id"]

        await _taken(stack, uniq, line_key, sender, question)
        assert await _sent(stack, sender, count=2) == (knowledge, connection_id)
    await close(api, session_id)


async def test_a_line_another_person_routes_stays_theirs_with_the_connection_made_and_the_ask_open(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    other_key = person_key(stack, uniq)
    other, api = other_key.api(stack.base_url()), person_key(stack, uniq).api(stack.base_url())
    line_key = uniq("line-key")
    theirs = await _line(other, line_key)
    session_id = await _asking_session(api, uniq)
    async with recording_route(
        other,
        uniq("their-route").replace("_", "-"),
        channel=LINE_CHANNEL,
        connection_id=theirs,
        target_kind="agent",
        target_name=await template(other, uniq),
        runs_as=other_key.key_id,
    ) as name:
        # Their connection ends and their route stands, so the account is free to connect and still routed.
        await other.delete(f"/api/connections/{theirs}")
        standing = await other.get(f"/api/conversations/{name}")

        await _connect_failing(api, await _asked(api, session_id), line_key)

        assert await other.get(f"/api/conversations/{name}") == standing
    await close(api, session_id)


async def test_a_route_of_another_line_under_the_name_the_connect_would_write_is_left_as_it_is(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    line_key = uniq("line-key")
    session_id = await _asking_session(api, uniq)
    async with recording_route(
        api,
        f"{LINE_CHANNEL}-{line_identity(line_key)}",
        channel=LINE_CHANNEL,
        connection_id=await _line(api, uniq("line-key")),
        target_kind="agent",
        target_name=await template(api, uniq),
        runs_as=key.key_id,
    ) as name:
        standing = await api.get(f"/api/conversations/{name}")

        await _connect_failing(api, await _asked(api, session_id), line_key)

        assert await api.get(f"/api/conversations/{name}") == standing
    await close(api, session_id)


async def test_the_route_of_an_account_with_capitals_and_signs_is_named_in_a_slug_s_letters(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person_key(stack, uniq).api(stack.base_url())
    token = uniq("line")
    account = f"+Main__{token}"
    session_id = await _asking_session(api, uniq, TWO_WAY_CHANNEL_CONNECTOR)
    ask_id = await _asked(api, session_id, TWO_WAY_CHANNEL_CONNECTOR)

    made = await api.post(
        "/api/connections/start",
        json={
            "connector_id": TWO_WAY_CHANNEL_CONNECTOR,
            "way": TWO_WAY_PASTE_WAY,
            "fields": {TWO_WAY_FIELD: account_key(account)},
            "ask": ask_id,
        },
    )

    route = await api.get(f"/api/conversations/{TWO_WAY_CHANNEL}-main-{token.replace('_', '-')}")
    assert (route["our_identity"], route["connection_id"]) == (account, made["connection_id"])
    assert (route["target_kind"], route["target_name"]) == ("session", session_id)
    await close(api, session_id)


async def test_a_line_s_route_given_to_another_person_reaches_the_first_one_s_session_no_more(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key, receiver_key = person_key(stack, uniq), person_key(stack, uniq)
    api, receiver = key.api(stack.base_url()), receiver_key.api(stack.base_url())
    line_key, own_key, sender = uniq("line-key"), uniq("line-key"), uniq("sender")
    session_id, own_session = await _asking_session(api, uniq), await _asking_session(receiver, uniq)
    question, knowledge = await _knowing(receiver, uniq, own_session)
    name = uniq("own-route").replace("_", "-")
    path = f"/api/conversations/{name}"
    body = recording_route_body(
        channel=LINE_CHANNEL,
        connection_id=await _line(api, line_key),
        target_kind="session",
        target_name=session_id,
        runs_as=key.key_id,
    )
    await api.post(path, json=body)

    await act_on_team_thing(stack.api(), "routes", name, "transfer", to=receiver_key.owner_id)

    await _taken(stack, uniq, line_key, uniq("sender"), "is this answered")
    own_line = await _line(receiver, own_key)
    theirs = {**body, "connection_id": own_line, "runs_as": receiver_key.key_id}
    assert await refusal_of(receiver, "POST", path, json=theirs) == (400, f"session {session_id} is not yours")
    await receiver.post(path, json={**theirs, "target_name": own_session})
    await _taken(stack, uniq, own_key, sender, question)
    assert await _sent(stack, sender) == (knowledge, own_line)
    assert await events_named(api, session_id, "input.received") == []
    await receiver.delete(path)
    await close(api, session_id)
    await close(receiver, own_session)


async def test_with_access_control_off_the_route_a_connect_writes_carries_no_key_and_answers(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    line_key, sender = uniq("line-key"), uniq("sender")
    with deployment_settings(stack, {"ACCESS_CONTROL_ENABLE": "false"}):
        api = stack.api()
        session_id = await _asking_session(api, uniq)
        question, knowledge = await _knowing(api, uniq, session_id)

        made = await api.post("/api/connections/start", json=_connect_for(await _asked(api, session_id), line_key))

        route = await api.get(f"/api/conversations/{LINE_CHANNEL}-{line_identity(line_key)}")
        assert (route["target_name"], route["connection_id"]) == (session_id, made["connection_id"])
        assert route["runs_as"] is None
        await _taken(stack, uniq, line_key, sender, question)
        assert await _sent(stack, sender) == (knowledge, made["connection_id"])
        await close(api, session_id)
