"""A route on a channel with a connector names a connection, and its identity is written from it: one route per account.

The write refuses what gives the account otherwise, a connection that is not the caller's to name and an account
another route answers for, the refused field named, at a create and at an edit alike. A read tells the route's owner,
and nobody else, why its connection is not served. A connection that is unshared, disconnected or gone with its owner
leaves the route standing, holding its account, answering nobody until it names a served one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.accounts import OwnedChoice

from tai42_e2e.channel_doors import taken_at_door
from tai42_e2e.connections import connect_shared
from tai42_e2e.echo_routes import echo_route_body
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.member_admin import handle_for_user, remove_member_raw
from tai42_e2e.notifications_feed import messages_naming, noted
from tai42_e2e.principals import PRINCIPALS_PATH
from tai42_e2e.route_reply_texts import UNAVAILABLE_TEXT
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach
from tai42_e2e_fixtures.line_steps import OUT_OF_USE_TEXT, line_identity
from tai42_e2e_kinds.names import LINE_CHANNEL, LINE_CONNECTOR, LINE_FIELD, LINE_WAY

from ._account_support import (
    ACCOUNT_DEADLINE,
    Holder,
    connect_line,
    echo_route,
    holder,
    line_message,
    paste_account,
    put_out_of_use,
    sends_to,
    slug,
    wait_failed_reply,
    wait_sends_to,
)

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:channels:e2e-line-channel",
        "kind:channels:e2e-two-way-channel",
        "kind:connectors",
        "kind:accounts",
        "mutable",
        "probe-tools",
        "store:redis",
        "topology:replicas",
        "setting:conversations:redis",
        "setting:manifest:connectors=e2e_line,e2e_two_way_channel",
        "setting:seeded-access-control",
    ),
]


async def _refused(api: ApiClient, name: str, body: dict[str, Any]) -> tuple[int, str, str | None]:
    """The status, the error and the field the write of the route ``name`` is refused with."""
    answer = await api.request_raw("POST", f"/api/conversations/{name}", json=body)
    refusal = answer.json()
    return answer.status_code, refusal["error"], refusal.get("field")


async def _connection_view(api: ApiClient, name: str) -> dict[str, Any]:
    return (await api.get(f"/api/conversations/{name}"))["connection"]


def _line_body(writer: Holder, connection_id: str) -> dict[str, Any]:
    """The body of ``writer``'s echo route on the line of ``connection_id``."""
    return echo_route_body(channel=LINE_CHANNEL, runs_as=writer.key_id, connection_id=connection_id)


async def _shared_line(owner: Holder, line_key: str) -> str:
    """The id of ``owner``'s line of ``line_key``, connected and shared with everyone."""
    return await connect_shared(owner.api, LINE_CONNECTOR, LINE_WAY, {LINE_FIELD: line_key})


async def test_a_route_that_does_not_name_a_connection_of_its_channel_is_refused_with_the_field(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person, other = await holder(stack, uniq), await holder(stack, uniq)
    foreign = (await connect_line(other.api, uniq("line-key")))["connection_id"]
    two_way = (await paste_account(person.api, uniq("account")))["connection_id"]
    unknown = uniq("connection")
    name = slug(uniq, "account-route")
    typed = echo_route_body(channel=LINE_CHANNEL, runs_as=person.key_id, our_identity="line-1")
    unnamed = {field: value for field, value in typed.items() if field != "our_identity"}

    bodies = {
        "typed identity": typed,
        "no account": unnamed,
        "another person's": _line_body(person, foreign),
        "unknown": _line_body(person, unknown),
        "another channel's": _line_body(person, two_way),
    }
    expected = {
        "typed identity": (400, "our_identity is written from the connection: give connection_id", "our_identity"),
        "no account": (400, f"a {LINE_CHANNEL} route needs a connection: set connection_id", "connection_id"),
        "another person's": (400, f"connection {foreign} is not yours", "connection_id"),
        "unknown": (400, f"connection {unknown} is not yours", "connection_id"),
        "another channel's": (400, f"connection {two_way} is not a {LINE_CHANNEL} connection", "connection_id"),
    }

    assert {given: await _refused(person.api, name, body) for given, body in bodies.items()} == expected
    assert name not in str(await person.api.get("/api/conversations"))

    await echo_route(person, name, LINE_CHANNEL, (await connect_line(person.api, uniq("line-key")))["connection_id"])
    standing = await person.api.get(f"/api/conversations/{name}")
    assert {given: await _refused(person.api, name, body) for given, body in bodies.items()} == expected
    assert await person.api.get(f"/api/conversations/{name}") == standing


async def test_a_route_s_identity_is_its_connection_s_and_a_second_write_edits_the_route(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    keys = [uniq("line-key"), uniq("line-key")]
    first, second = [(await connect_line(person.api, line_key))["connection_id"] for line_key in keys]
    name = slug(uniq, "account-route")

    made = await echo_route(person, name, LINE_CHANNEL, first)

    assert (made["created"], made["route"]["our_identity"]) == (True, line_identity(keys[0]))
    assert made["route"]["connection"] == {
        "connection_id": first,
        "account_identity": line_identity(keys[0]),
        "refusal": None,
    }
    edited = await echo_route(person, name, LINE_CHANNEL, second)
    assert (edited["created"], edited["route_name"]) == (False, name)
    read = await person.on(stack, stack.port_b).get(f"/api/conversations/{name}")
    assert (read["connection_id"], read["our_identity"]) == (second, line_identity(keys[1]))

    other = slug(uniq, "account-route")
    await echo_route(person, other, LINE_CHANNEL, first)
    taken = (409, f"{line_identity(keys[0])} is routed by {other}", "connection_id")
    assert await _refused(person.api, name, _line_body(person, first)) == taken
    assert await person.api.get(f"/api/conversations/{name}") == read


async def test_a_route_s_name_is_a_slug(channel_accounts_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    person = await holder(channel_accounts_stack, uniq)
    connection_id = (await connect_line(person.api, uniq("line-key")))["connection_id"]

    status, error, _field = await _refused(person.api, "Not_A_Slug", _line_body(person, connection_id))

    not_a_slug = "invalid conversation route: route_name: String should match pattern '^[a-z0-9-]+$'"
    assert (status, error) == (400, not_a_slug)


async def test_a_line_out_of_use_is_named_by_a_route_and_its_refusal_read_there(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    line_key = uniq("line-key")
    connection_id = (await connect_line(person.api, line_key))["connection_id"]
    await put_out_of_use(stack, uniq, line_identity(line_key))

    made = await echo_route(person, slug(uniq, "account-route"), LINE_CHANNEL, connection_id)

    assert (made["created"], made["route"]["our_identity"]) == (True, line_identity(line_key))
    assert made["route"]["connection"]["refusal"] == f"your line for {LINE_CHANNEL}: {OUT_OF_USE_TEXT}"


async def test_an_account_has_one_route_whoever_writes_the_second(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    admin, person = await holder(stack, uniq, role="admin"), await holder(stack, uniq)
    line_key = uniq("line-key")
    connection_id = await _shared_line(admin, line_key)
    try:
        name = slug(uniq, "account-route")
        await echo_route(admin, name, LINE_CHANNEL, connection_id)
        taken = (409, f"{line_identity(line_key)} is routed by {name}", "connection_id")

        for writer in (admin, person):
            body = _line_body(writer, connection_id)
            assert await _refused(writer.on(stack, stack.port_b), slug(uniq, "second-route"), body) == taken
        # The names are one list: another person's write under a standing one makes no second route.
        not_theirs = (404, out_of_reach("route", name), None)
        assert await _refused(person.api, name, _line_body(person, connection_id)) == not_theirs

        await admin.api.delete(f"/api/conversations/{name}")
        freed = await echo_route(person, slug(uniq, "account-route"), LINE_CHANNEL, connection_id)
        assert freed["route"]["our_identity"] == line_identity(line_key)
    finally:
        await admin.api.delete(f"/api/connections/{connection_id}")


async def test_a_line_unshared_under_a_person_s_route_answers_nobody_and_the_route_s_owner_alone_reads_why(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    admin, person = await holder(stack, uniq, role="admin"), await holder(stack, uniq)
    reader = await holder(stack, uniq)
    line_key, sender = uniq("line-key"), uniq("sender")
    connection_id = await _shared_line(admin, line_key)
    try:
        name = slug(uniq, "account-route")
        await echo_route(person, name, LINE_CHANNEL, connection_id)
        await person.api.post(f"/api/conversations/{name}/share", json={"with": [reader.principal]})
        served = line_message(uniq, line_key, sender, "shared")
        assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, served)).ended == "accepted"
        await wait_sends_to(stack, LINE_CHANNEL, sender)

        await admin.api.post(f"/api/connections/{connection_id}/unshare")

        named = {"connection_id": connection_id, "account_identity": line_identity(line_key)}
        refused = {**named, "refusal": f"connection {connection_id} is not yours"}
        person_on_b = person.on(stack, stack.port_b)
        assert await _connection_view(person_on_b, name) == refused
        assert (await listed_rows(person_on_b, "/api/conversations", key="route_name"))[name]["connection"] == refused
        seen = await _connection_view(reader.api, name)
        assert {key: seen[key] for key in named} == named
        assert seen.get("refusal") is None
        unserved = line_message(uniq, line_key, sender, "unshared")
        assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, unserved)).ended == "accepted"
        assert (await wait_failed_reply(person.api, name))["delivery_status"] == "failed"
        assert [send["text"] for send in sends_to(stack, LINE_CHANNEL, sender)] == ["shared"]

        await admin.api.post(f"/api/connections/{connection_id}/share", json={"with": "*"})

        later = uniq("sender")
        again = line_message(uniq, line_key, later, "shared again")
        assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, again)).ended == "accepted"
        (reply,) = await wait_sends_to(stack, LINE_CHANNEL, later)
        assert (reply["text"], reply["connection_id"]) == ("shared again", connection_id)
    finally:
        await admin.api.delete(f"/api/connections/{connection_id}")


async def test_a_route_outlives_its_connection_and_answers_again_once_it_names_a_new_one(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    line_key, sender = uniq("line-key"), uniq("sender")
    account = line_identity(line_key)
    gone = (await connect_line(person.api, line_key))["connection_id"]
    name = slug(uniq, "account-route")
    await echo_route(person, name, LINE_CHANNEL, gone)

    await person.api.delete(f"/api/connections/{gone}")

    assert await _connection_view(person.api, name) == {
        "connection_id": gone,
        "account_identity": account,
        "refusal": f"connection {gone} does not exist (deleted)",
    }
    post = line_message(uniq, line_key, sender, "hello")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, post)).ended == "no_connection"

    anew = (await connect_line(person.api, line_key))["connection_id"]
    taken = (409, f"{account} is routed by {name}", "connection_id")
    assert await _refused(person.api, slug(uniq, "second-route"), _line_body(person, anew)) == taken
    assert (await echo_route(person, name, LINE_CHANNEL, anew))["route"]["connection"]["refusal"] is None
    assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, post)).ended == "accepted"
    (reply,) = await wait_sends_to(stack, LINE_CHANNEL, sender)
    assert (reply["text"], reply["connection_id"]) == ("hello", anew)


async def test_a_message_a_sharee_sends_by_hand_goes_out_from_the_route_owner_s_own_line(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person, sharee = await holder(stack, uniq), await holder(stack, uniq)
    line_key, sender = uniq("line-key"), uniq("sender")
    connection_id = (await connect_line(person.api, line_key))["connection_id"]
    name = slug(uniq, "account-route")
    await echo_route(person, name, LINE_CHANNEL, connection_id)
    await person.api.post(f"/api/conversations/{name}/share", json={"with": [sharee.principal]})
    post = line_message(uniq, line_key, sender, "hello")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, post)).ended == "accepted"
    await wait_sends_to(stack, LINE_CHANNEL, sender)
    (thread,) = (await sharee.api.get(f"/api/conversations/{name}/threads"))["items"]

    by_hand = {"thread_id": thread["thread_id"], "text": "by hand"}
    await sharee.api.post(f"/api/conversations/{name}/thread/messages", json=by_hand)

    _reply, sent = await wait_sends_to(stack, LINE_CHANNEL, sender, count=2)
    assert (sent["text"], sent["our_identity"]) == ("by hand", line_identity(line_key))
    assert sent["connection_id"] == connection_id


async def _remove(admin: Holder, ending: Holder, owned: OwnedChoice) -> None:
    """``admin`` removes the member ``ending``, what they own kept or deleted."""
    ended = await remove_member_raw(admin.api, await handle_for_user(admin.api, ending.principal), owned=owned)
    assert ended.status_code == 200, ended.text


def _told_gone(connection_id: str, route: str) -> str:
    """What the owner of ``route`` is told of its line, gone with the account it belonged to."""
    return f"connection {connection_id} does not exist (deleted). Name another line on {route}, or delete it."


async def test_the_owner_of_a_route_is_told_when_its_line_goes_with_the_account_it_belonged_to(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    admin, ending = await holder(stack, uniq, role="admin"), await holder(stack, uniq, role="admin")
    person = await holder(stack, uniq)
    keys = [uniq("line-key"), uniq("line-key")]
    read, unread = [await _shared_line(ending, line_key) for line_key in keys]
    name, unread_name = slug(uniq, "account-route"), slug(uniq, "account-route")
    await echo_route(person, name, LINE_CHANNEL, read)
    await echo_route(person, unread_name, LINE_CHANNEL, unread)
    await person.api.post(f"/api/conversations/{name}/share", json={"with": [admin.principal]})
    own_line = (await connect_line(ending.api, uniq("line-key")))["connection_id"]
    own_route = slug(uniq, "account-route")
    await echo_route(ending, own_route, LINE_CHANNEL, own_line)

    reading = await admin.api.get(f"{PRINCIPALS_PATH}/{ending.principal}/end")

    holders = {used["name"]: [held["summary"] for held in used["holders"]] for used in reading["used_by_others"]}
    everyone = "everyone without another line, and whoever names it"
    assert holders == {
        read: [everyone, f"conversation route '{name}' answers from connection {read}"],
        unread: [everyone, "conversation route: 1 you may not read"],
    }

    await _remove(admin, ending, "delete")

    gone = f"connection {read} does not exist (deleted)"
    await noted(person.api, gone, deadline=ACCOUNT_DEADLINE)
    assert await messages_naming(person.api, gone) == [_told_gone(read, name)]
    assert (await _connection_view(person.api, name))["refusal"] == gone
    late = line_message(uniq, keys[0], uniq("sender"), "anyone there")
    assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, late)).ended == "no_connection"
    # The ended account's own route went with it: its name is free for a new one.
    line = (await connect_line(person.api, uniq("line-key")))["connection_id"]
    assert (await echo_route(person, own_route, LINE_CHANNEL, line))["created"] is True


async def test_what_an_ended_account_kept_passes_live_its_routes_stopped_and_its_private_lines_gone(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    admin, ending = await holder(stack, uniq, role="admin"), await holder(stack, uniq, role="admin")
    person = await holder(stack, uniq)
    routed_key, own_key = uniq("line-key"), uniq("line-key")
    routed, own = await _shared_line(ending, routed_key), await _shared_line(ending, own_key)
    unshared = await _shared_line(ending, uniq("line-key"))
    private = (await connect_line(ending.api, uniq("line-key")))["connection_id"]
    on_routed, on_unshared, on_own, on_private = (slug(uniq, "account-route") for _ in range(4))
    await echo_route(person, on_routed, LINE_CHANNEL, routed)
    await echo_route(person, on_unshared, LINE_CHANNEL, unshared)
    await echo_route(ending, on_own, LINE_CHANNEL, own)
    await echo_route(ending, on_private, LINE_CHANNEL, private)
    await ending.api.post(f"/api/connections/{unshared}/unshare")

    await _remove(admin, ending, "keep")
    try:
        # A shared line is the administrator's now, and goes on answering on another person's route.
        sender = uniq("sender")
        post = line_message(uniq, routed_key, sender, "still here")
        assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, post)).ended == "accepted"
        (reply,) = await wait_sends_to(stack, LINE_CHANNEL, sender)
        assert (reply["text"], reply["connection_id"]) == ("still here", routed)

        # The account's own routes are the administrator's with no key: a message runs no turn.
        kept = await admin.api.get(f"/api/conversations/{on_own}")
        assert (kept["owner"], kept["runs_as"], kept["connection"]["refusal"]) == (admin.principal, None, None)
        stopped = line_message(uniq, own_key, sender, "is this answered")
        assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, stopped)).ended == "accepted"
        _reply, refused = await wait_sends_to(stack, LINE_CHANNEL, sender, count=2)
        assert (refused["text"], refused["connection_id"]) == (UNAVAILABLE_TEXT, own)

        # A private line went with the account, whoever routes it.
        kept = await admin.api.get(f"/api/conversations/{on_private}")
        assert (kept["owner"], kept["runs_as"]) == (admin.principal, None)
        assert kept["connection"]["refusal"] == f"connection {private} does not exist (deleted)"
        await noted(person.api, unshared, deadline=ACCOUNT_DEADLINE)
        assert await messages_naming(person.api, unshared) == [_told_gone(unshared, on_unshared)]
        assert await messages_naming(person.api, routed) == []
        # Nobody gets a note of the route on it: the administrator it passed to reads of it in the end's note.
        await noted(admin.api, on_private, deadline=ACCOUNT_DEADLINE)
        (ended,) = await messages_naming(admin.api, on_private)
        assert "'s account was removed." in ended
        assert await messages_naming(person.api, on_private) == []
    finally:
        for connection_id in (routed, own):
            await admin.api.delete(f"/api/connections/{connection_id}")
