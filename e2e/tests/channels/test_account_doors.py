"""A channel's door runs its steps in one order: the body's bound, the secret, the account's connection, the repeat, the
route and its turn, whichever replica takes the post.

A post ends at the first step it does not pass, and nothing past that step has happened: a post refused for its size or
its secret reads no connection, and one for an account nobody connected claims no message. A message and its reply
read the connection once each. A turn that cannot run, for the route's key or its target, answers so from the account.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tai42_e2e.channel_doors import post_at_door, taken_at_door
from tai42_e2e.channel_recordings import recording_route_body
from tai42_e2e.echo_routes import ECHO_TOOL
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT, UNAVAILABLE_TEXT
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import wait_served
from tai42_e2e_fixtures.account_channel import DOOR_BODY_BYTES_MAX, AccountPost
from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.line_steps import line_identity
from tai42_e2e_fixtures.two_way_steps import account_key
from tai42_e2e_kinds.names import LINE_CHANNEL, LINE_FIELD, TWO_WAY_CHANNEL, TWO_WAY_FIELD

from ._account_support import (
    connect_line,
    echo_route,
    holder,
    paste_account,
    reads_of,
    sends_to,
    slug,
    transcript_of,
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

type _Connect = Callable[[ApiClient, str], Awaitable[dict[str, Any]]]


@pytest.mark.parametrize(
    ("channel", "connect", "account_of", "credential_of"),
    [
        (LINE_CHANNEL, connect_line, line_identity, lambda name: {LINE_FIELD: fingerprint(name)}),
        (TWO_WAY_CHANNEL, paste_account, str, lambda name: {TWO_WAY_FIELD: fingerprint(account_key(name))}),
    ],
    ids=["line", "two-way"],
)
async def test_a_post_ends_at_the_first_step_it_does_not_pass_on_either_replica(
    channel_accounts_stack: TaiStack,
    uniq: Callable[[str], str],
    channel: str,
    connect: _Connect,
    account_of: Callable[[str], str],
    credential_of: Callable[[str], dict[str, str]],
) -> None:
    stack = channel_accounts_stack
    port_a, port_b = stack.port_a, stack.port_b
    person = await holder(stack, uniq)
    name = uniq("account")
    account, sender = account_of(name), uniq("sender")

    def message(text: str) -> AccountPost:
        return AccountPost(account=account, message_id=uniq("message"), client_address=sender, text=text)

    # The bound is read before the secret, and neither refusal reads a connection.
    over = message("x" * DOOR_BODY_BYTES_MAX)
    assert (await post_at_door(stack, port_a, channel, over, secret="not the secret")).status_code == 413
    first = message("before the route")
    assert (await post_at_door(stack, port_b, channel, first, secret="not the secret")).status_code == 401
    assert reads_of(stack, channel, account) == []

    # An account nobody connected ends the post before the message is claimed: once connected, it is no repeat.
    assert (await taken_at_door(stack, port_a, channel, first)).ended == "no_connection"
    connection_id = (await connect(person.api, name))["connection_id"]
    unrouted = await taken_at_door(stack, port_b, channel, first)
    assert unrouted.ended == "no_route"
    repeated = await taken_at_door(stack, port_a, channel, first)
    assert repeated.ended == "repeated"
    assert repeated.pid != unrouted.pid, "one process answered both replicas' ports"

    await echo_route(person, slug(uniq, "account-route"), channel, connection_id)
    routed = message(uniq("words"))
    assert (await taken_at_door(stack, port_a, channel, routed)).ended == "accepted"
    (reply,) = await wait_sends_to(stack, channel, sender)
    assert (reply["act"], reply["text"], reply["our_identity"]) == ("notify", routed.text, account)
    assert (reply["connection_id"], reply["credential"]) == (connection_id, credential_of(name))

    assert (await taken_at_door(stack, port_b, channel, routed)).ended == "repeated"
    again = message(uniq("words"))
    assert (await taken_at_door(stack, port_b, channel, again)).ended == "accepted"
    sent = await wait_sends_to(stack, channel, sender, count=2)
    assert [send["text"] for send in sent] == [routed.text, again.text]


async def test_a_message_and_its_reply_read_the_connection_once_each(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    line_key, sender = uniq("line-key"), uniq("sender")
    account = line_identity(line_key)
    made = await connect_line(person.api, line_key)
    await echo_route(person, slug(uniq, "account-route"), LINE_CHANNEL, made["connection_id"])

    post = AccountPost(account=account, message_id=uniq("message"), client_address=sender, text="hello")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, post)).ended == "accepted"

    await wait_sends_to(stack, LINE_CHANNEL, sender)
    assert reads_of(stack, LINE_CHANNEL, account) == ["door", "send"]


async def test_two_accounts_of_one_channel_answer_each_from_its_own_connection(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    sender = uniq("sender")
    expected = []
    for port in (stack.port_a, stack.port_b):
        person = await holder(stack, uniq)
        line_key = uniq("line-key")
        made = await connect_line(person.api, line_key)
        await echo_route(person, slug(uniq, "account-route"), LINE_CHANNEL, made["connection_id"])
        account = line_identity(line_key)
        post = AccountPost(account=account, message_id=uniq("message"), client_address=sender, text=account)
        assert (await taken_at_door(stack, port, LINE_CHANNEL, post)).ended == "accepted"
        expected.append((account, account, made["connection_id"]))
        await wait_sends_to(stack, LINE_CHANNEL, sender, count=len(expected))

    sent = sends_to(stack, LINE_CHANNEL, sender)
    assert [(send["text"], send["our_identity"], send["connection_id"]) for send in sent] == expected


async def test_a_route_whose_key_was_revoked_answers_unavailable_from_its_line_and_its_turn_says_denied(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    line_key, sender, name = uniq("line-key"), uniq("sender"), slug(uniq, "account-route")
    made = await connect_line(person.api, line_key)
    await echo_route(person, name, LINE_CHANNEL, made["connection_id"])
    await stack.api().delete(f"/api/auth/api-keys/{person.key_id}")

    post = AccountPost(account=line_identity(line_key), message_id=uniq("message"), client_address=sender, text="hello")
    assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, post)).ended == "accepted"

    (reply,) = await wait_sends_to(stack, LINE_CHANNEL, sender)
    assert (reply["text"], reply["connection_id"]) == (UNAVAILABLE_TEXT, made["connection_id"])
    (turn,) = await transcript_of(person.api, name, sender)
    assert turn["answer_status"] == "error"
    assert turn["error"].startswith(f"turn denied: the channel:{LINE_CHANNEL} door's identity cannot be bound")


async def test_a_route_whose_target_left_its_owner_s_reach_answers_an_error_from_its_line_and_its_turn_names_it(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    maker, person = await holder(stack, uniq), await holder(stack, uniq)
    line_key, sender, name = uniq("line-key"), uniq("sender"), slug(uniq, "account-route")
    account, preset = line_identity(line_key), uniq("preset")
    connection_id = (await connect_line(person.api, line_key))["connection_id"]
    fixed = {"name": preset, "base_tool": ECHO_TOOL, "description": "echo", "fixed_kwargs": {"payload": "within reach"}}
    await maker.api.post("/api/presets", json=fixed)
    await maker.api.post(f"/api/presets/{preset}/share", json={"with": [person.principal]})
    await wait_served(stack, preset, token=person.token)
    body = recording_route_body(
        channel=LINE_CHANNEL,
        target_kind="tool",
        target_name=preset,
        runs_as=person.key_id,
        connection_id=connection_id,
    )
    await person.api.post(f"/api/conversations/{name}", json={**body, "start_expr": {"content": "{}"}})

    async def answered(text: str, port: int, count: int) -> tuple[str, str]:
        """The words and the connection of the reply to ``sender``'s message ``text``, their ``count``th."""
        post = AccountPost(account=account, message_id=uniq("message"), client_address=sender, text=text)
        assert (await taken_at_door(stack, port, LINE_CHANNEL, post)).ended == "accepted"
        reply = (await wait_sends_to(stack, LINE_CHANNEL, sender, count=count))[-1]
        return reply["text"], reply["connection_id"]

    assert await answered("before", stack.port_a, 1) == ("within reach", connection_id)

    await maker.api.post(f"/api/presets/{preset}/unshare")

    assert await answered("after", stack.port_b, 2) == (ERROR_ANSWER_TEXT, connection_id)
    turn = (await transcript_of(person.api, name, sender))[-1]
    assert (turn["answer_status"], turn["error"]) == ("error", f"turn error: unknown tool: {preset}")
