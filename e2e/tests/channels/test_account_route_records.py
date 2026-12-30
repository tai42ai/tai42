"""A line route's record under the acts that move it: a backup's restore, an administrator's change of its owner, and a
tool that names it.

The restore writes a route's identity anew from its connection and leaves out the route whose connection did not come
back. A route given to another person carries no key and names a line that is not theirs: it answers nobody until they
name a key and a line of their own.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest

from tai42_e2e import Infra, StackConfig, StackResources
from tai42_e2e.booting import boot_stack, connector_keys
from tai42_e2e.channel_doors import taken_at_door
from tai42_e2e.channel_recordings import recording_route_body
from tai42_e2e.echo_routes import ECHO_TOOL, echo_route_body
from tai42_e2e.httpapi import refusal_of
from tai42_e2e.manifests import build_channel_accounts_stack
from tai42_e2e.manifests.sessions import RECORDING_CHANNEL_MODULE
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e.tool_calls import answer_of, call_as
from tai42_e2e.variants import Variants
from tai42_e2e_fixtures.line_steps import line_identity
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL
from tai42_e2e_kinds.names import LINE_CHANNEL

from ._account_support import (
    connect_line,
    echo_route,
    holder,
    line_message,
    sends_to,
    slug,
    wait_failed_reply,
    wait_sends_to,
)

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:accounts",
        "kind:channels:e2e-line-channel",
        "kind:connectors",
        "kind:identity",
        "probe-tools",
        "setting:channel:recording",
        "setting:conversations:redis",
        "setting:router:backup",
        "setting:router:ownership",
        "setting:tool:builtin-doors",
        "topology:replicas",
    ),
]

_CONNECTIONS = "connector_connections"
_ROUTES = "conversations"

#: The start handing the echo tool a message's words, or an event's.
_EVENT_OR_MESSAGE = "{payload: (if .event then .event.payload.text else .message end)}"


def _with_the_acts(res: StackResources, variants: Variants) -> StackConfig:
    base = build_channel_accounts_stack(res, variants)
    manifest = {
        **base.manifest,
        "channel_modules": [*base.manifest["channel_modules"], RECORDING_CHANNEL_MODULE],
        "routers_modules": [
            *base.manifest["routers_modules"],
            "tai42_skeleton.routers.backup",
            "tai42_skeleton.routers.ownership",
        ],
        "tools": [
            *base.manifest["tools"],
            {"title": "builtin-doors", "module": "tai42_skeleton.tools.builtin.doors"},
        ],
    }
    return replace(base, name="channel-account-records", manifest=manifest)


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The channel accounts stack with the backup and ownership doors, the door tools and a channel of no connector."""
    root = tmp_path_factory.mktemp("channel-account-records")
    yield from boot_stack(infra, root, _with_the_acts, resource_kwargs=connector_keys(), seed_auth=True)


async def _exported(stack: TaiStack) -> dict[str, Any]:
    """The backup document of the connections and the routes."""
    response = await stack.api().request_raw("POST", "/api/backup/export", json={"sections": [_ROUTES, _CONNECTIONS]})
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_restored_route_answers_from_its_restored_line_and_one_whose_line_is_not_restored_is_left_out(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await holder(stack, uniq)
    line_key, sender = uniq("line-key"), uniq("sender")
    kept = (await connect_line(person.api, line_key))["connection_id"]
    lost = (await connect_line(person.api, uniq("line-key")))["connection_id"]
    name, left_out = slug(uniq, "account-route"), slug(uniq, "account-route")
    await echo_route(person, name, LINE_CHANNEL, kept)
    await echo_route(person, left_out, LINE_CHANNEL, lost)

    document = await _exported(stack)
    for route in (name, left_out):
        await person.api.delete(f"/api/conversations/{route}")
    for connection_id in (kept, lost):
        await person.api.delete(f"/api/connections/{connection_id}")
    routes = {row["route_name"]: row for row in document["sections"][_ROUTES]["routes"]}
    connections = {row["connection_id"]: row for row in document["sections"][_CONNECTIONS]}
    # The row's own identity is not read: the restore takes it from the connection.
    stale = {**routes[name], "our_identity": uniq("line-stale")}
    sections = {_ROUTES: {"routes": [stale, routes[left_out]]}, _CONNECTIONS: [connections[kept]]}
    body = {"document": {**document, "sections": sections}, "sections": [_ROUTES, _CONNECTIONS], "mode": "skip"}

    reports = (await stack.api(stack.port_b).post("/api/backup/import", json=body))["sections"]

    assert (reports[_CONNECTIONS]["created"], reports[_CONNECTIONS]["errors"]) == (1, [])
    restored = reports[_ROUTES]
    assert (restored["created"], restored["skipped"]) == (1, 1)
    assert restored["errors"] == [f"route '{left_out}': connection {lost} is not yours"]
    route = await person.api.get(f"/api/conversations/{name}")
    assert (route["our_identity"], route["connection_id"]) == (line_identity(line_key), kept)
    assert route["connection"]["refusal"] is None
    await person.api.get(f"/api/conversations/{left_out}", expect=404)
    post = line_message(uniq, line_key, sender, "back again")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, post)).ended == "accepted"
    (reply,) = await wait_sends_to(stack, LINE_CHANNEL, sender)
    assert (reply["text"], reply["connection_id"]) == ("back again", kept)


async def test_a_route_given_to_another_person_answers_nobody_until_they_name_a_line_and_a_key_of_theirs(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    maker, receiver = await holder(stack, uniq), await holder(stack, uniq)
    line_key, sender = uniq("line-key"), uniq("sender")
    makers_line = (await connect_line(maker.api, line_key))["connection_id"]
    name = slug(uniq, "account-route")
    await echo_route(maker, name, LINE_CHANNEL, makers_line)

    await act_on_team_thing(stack.api(), "routes", name, "transfer", to=receiver.principal)

    not_theirs = f"connection {makers_line} is not yours"
    given = await receiver.on(stack, stack.port_b).get(f"/api/conversations/{name}")
    assert (given["owner"], given["runs_as"]) == (receiver.principal, None)
    assert given["connection"]["refusal"] == not_theirs
    unanswered = line_message(uniq, line_key, sender, "is this answered")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, unanswered)).ended == "accepted"
    denied = f"turn denied: the channel:{LINE_CHANNEL} door's identity cannot be bound: it names no key"
    assert (await wait_failed_reply(receiver.api, name))["error"] == denied
    assert sends_to(stack, LINE_CHANNEL, sender) == []

    path = f"/api/conversations/{name}"
    body = echo_route_body(channel=LINE_CHANNEL, runs_as=receiver.key_id, connection_id=makers_line)
    assert await refusal_of(receiver.api, "POST", path, json=body) == (400, not_theirs)
    own_key, later = uniq("line-key"), uniq("sender")
    own_line = (await connect_line(receiver.api, own_key))["connection_id"]
    edited = await echo_route(receiver, name, LINE_CHANNEL, own_line)
    assert (edited["created"], edited["route"]["runs_as"]) == (False, receiver.key_id)
    post = line_message(uniq, own_key, later, "hello")
    assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, post)).ended == "accepted"
    (reply,) = await wait_sends_to(stack, LINE_CHANNEL, later)
    assert (reply["text"], reply["connection_id"]) == ("hello", own_line)


async def test_the_event_tool_takes_a_line_route_by_its_name_and_the_answer_goes_out_from_the_line(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await holder(stack, uniq)
    line_key, sender = uniq("line-key"), uniq("sender")
    connection_id = (await connect_line(person.api, line_key))["connection_id"]
    name = slug(uniq, "account-route")
    body = echo_route_body(channel=LINE_CHANNEL, runs_as=person.key_id, connection_id=connection_id)
    await person.api.post(f"/api/conversations/{name}", json={**body, "start_expr": {"content": _EVENT_OR_MESSAGE}})
    post = line_message(uniq, line_key, sender, "hello")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, post)).ended == "accepted"
    await wait_sends_to(stack, LINE_CHANNEL, sender)

    event = {"event_id": uniq("event"), "kind": "status", "payload": {"text": "it is ready"}}
    arguments = {"route_name": name, "event": event, "address": sender}
    answer_of(await call_as(stack, person.token, "send_conversation_event", arguments))

    sent = await wait_sends_to(stack, LINE_CHANNEL, sender, count=2)
    assert [(send["text"], send["connection_id"]) for send in sent] == [
        ("hello", connection_id),
        ("it is ready", connection_id),
    ]


async def test_a_route_on_a_channel_of_no_connector_names_no_connection(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await holder(stack, uniq)
    connection_id = (await connect_line(person.api, uniq("line-key")))["connection_id"]
    body = recording_route_body(
        channel=RECORDING_CHANNEL,
        target_kind="tool",
        target_name=ECHO_TOOL,
        runs_as=person.key_id,
        connection_id=connection_id,
    )

    refused = await person.api.request_raw("POST", f"/api/conversations/{slug(uniq, 'account-route')}", json=body)

    told = refused.json()
    assert (refused.status_code, told["field"]) == (400, "connection_id")
    assert told["error"] == (f"a {RECORDING_CHANNEL} route names no connection: {RECORDING_CHANNEL} has no connector")
