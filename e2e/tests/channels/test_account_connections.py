"""A channel's accounts are the connections of its connector: named by the channels listing, connected on each way the
connector declares, one connection per account, shared with the deployment and disconnected.

A connect started on one replica is read on the other. The connector's steps name the account, set it up and refuse it
in the words the person reads, a refusal writing nothing, and no view tells a credential.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.channel_doors import taken_at_door
from tai42_e2e.connections import (
    assert_connect_fails,
    connect_shared,
    connected_accounts,
    connections_of,
    connector_directory,
    reconnect,
    refused_connect,
)
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures import line_steps, two_way_steps
from tai42_e2e_fixtures.account_channel import AccountPost
from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.line_steps import (
    UNREACHABLE_TEXT,
    VERIFY_REFUSAL,
    VERIFY_REFUSED_KEY,
    VERIFY_UNREACHABLE_KEY,
    line_identity,
    line_name,
)
from tai42_e2e_fixtures.two_way_steps import (
    EXCHANGE_REFUSAL,
    EXCHANGE_REFUSED_ACCOUNT,
    UNKNOWN_KEY_REFUSAL,
    account_key,
    exchange_key,
)
from tai42_e2e_kinds.names import (
    LINE_CHANNEL,
    LINE_CONNECTOR,
    LINE_DETAIL,
    LINE_FIELD,
    LINE_WAY,
    TWO_WAY_CHANNEL,
    TWO_WAY_CHANNEL_CONNECTOR,
    TWO_WAY_FIELD,
    TWO_WAY_PASTE_WAY,
    TWO_WAY_SIGNUP_FIELD,
    TWO_WAY_SIGNUP_WAY,
)

from ._account_support import connect_line, end_sign_up, holder, paste_account, sign_up

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:channels:e2e-line-channel",
        "kind:channels:e2e-two-way-channel",
        "kind:connectors",
        "kind:accounts",
        "mutable",
        "store:redis",
        "topology:replicas",
        "setting:manifest:connectors=e2e_line,e2e_two_way_channel",
        "setting:seeded-access-control",
        "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
    ),
]


def _line(line_key: str) -> tuple[str, str, dict[str, str]]:
    """The connect of the line of ``line_key``: its connector, the way and the fields."""
    return LINE_CONNECTOR, LINE_WAY, {LINE_FIELD: line_key}


def _paste(key: str) -> tuple[str, str, dict[str, str]]:
    """The connect of the two-way account whose pasted key is ``key``."""
    return TWO_WAY_CHANNEL_CONNECTOR, TWO_WAY_PASTE_WAY, {TWO_WAY_FIELD: key}


async def test_the_channels_listing_names_each_channel_s_connector(channel_accounts_stack: TaiStack) -> None:
    listing = await channel_accounts_stack.api().get("/api/channels")

    assert listing == {
        "channels": [
            {"name": LINE_CHANNEL, "connector_id": LINE_CONNECTOR, "identity_hint": None},
            {"name": TWO_WAY_CHANNEL, "connector_id": TWO_WAY_CHANNEL_CONNECTOR, "identity_hint": None},
        ]
    }


async def test_the_directory_tells_each_connector_s_accounts_and_its_ways_in_order(
    channel_accounts_stack: TaiStack,
) -> None:
    directory = await connector_directory(channel_accounts_stack.api())

    line, two_way = directory[LINE_CONNECTOR], directory[TWO_WAY_CHANNEL_CONNECTOR]
    assert (line["cardinality"], line["noun"]) == ("many", {"one": "line", "many": "lines"})
    assert line["details_labels"] == [{"key": LINE_DETAIL, "label": "Line name"}]
    assert (two_way["cardinality"], two_way["noun"]) == ("many", {"one": "account", "many": "accounts"})
    ways = {
        connector["id"]: [
            (way["id"], way["kind"], [(field["key"], field["secret"]) for field in way["fields"]])
            for way in connector["ways"]
        ]
        for connector in (line, two_way)
    }
    assert ways == {
        LINE_CONNECTOR: [(LINE_WAY, "form", [(LINE_FIELD, True)])],
        TWO_WAY_CHANNEL_CONNECTOR: [
            (TWO_WAY_SIGNUP_WAY, "external", [(TWO_WAY_SIGNUP_FIELD, True)]),
            (TWO_WAY_PASTE_WAY, "form", [(TWO_WAY_FIELD, True)]),
        ],
    }


async def test_a_line_s_connection_carries_the_account_its_steps_name_and_no_view_its_key(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    line_key = uniq("line-key")
    account = line_identity(line_key)

    made = await connect_line(person.on(stack, stack.port_a), line_key)

    on_b = person.on(stack, stack.port_b)
    view = await on_b.get(f"/api/connections/{made['connection_id']}")
    for told in (made, view):
        assert (told["account_identity"], told["details"]) == (account, {LINE_DETAIL: line_name(account)})
        assert (told["owner"], told["visibility"], told["state"]) == (person.principal, "private", "connected")
    listed = await connections_of(on_b, LINE_CONNECTOR)
    assert [item["connection_id"] for item in listed] == [made["connection_id"]]
    assert line_key not in json.dumps([made, view, listed])
    assert decoded_records(stack, line_steps.after_connect_key(account)) == [
        {"connection_id": made["connection_id"], "credential": fingerprint(line_key)}
    ]


async def test_an_account_signed_up_on_the_service_s_page_is_connected_with_the_credential_it_yields(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    account, pin = uniq("account"), uniq("pin")

    status, completed = await sign_up(person.on(stack, stack.port_a), person.on(stack, stack.port_b), account, pin)

    assert (status, completed["kind"]) == (200, "success"), completed
    view = await person.on(stack, stack.port_a).get(f"/api/connections/{completed['connection_id']}")
    assert (view["account_identity"], view["way"], view["state"]) == (account, TWO_WAY_SIGNUP_WAY, "connected")
    assert not [secret for secret in (pin, account_key(account)) if secret in json.dumps(view)]
    credential = fingerprint(account_key(account))
    (exchanged,) = decoded_records(stack, exchange_key(account))
    assert exchanged["credential"] == credential
    assert decoded_records(stack, two_way_steps.after_connect_key(account)) == [
        {
            "connection_id": completed["connection_id"],
            "field": TWO_WAY_FIELD,
            "credential": credential,
            "setup_pin": fingerprint(pin),
        }
    ]


async def test_a_pasted_account_carries_the_same_credential_field_and_no_pin(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    account = uniq("account")

    made = await paste_account(person.api, account)

    assert (made["account_identity"], made["way"]) == (account, TWO_WAY_PASTE_WAY)
    assert decoded_records(stack, exchange_key(account)) == []
    assert decoded_records(stack, two_way_steps.after_connect_key(account)) == [
        {
            "connection_id": made["connection_id"],
            "field": TWO_WAY_FIELD,
            "credential": fingerprint(account_key(account)),
            "setup_pin": None,
        }
    ]


@pytest.mark.parametrize(
    ("connect", "refusal"),
    [
        (_line(VERIFY_REFUSED_KEY), f"{LINE_CHANNEL}: {VERIFY_REFUSAL}"),
        (_paste("a key of nothing"), f"{TWO_WAY_CHANNEL}: {UNKNOWN_KEY_REFUSAL}"),
        (_paste(account_key(EXCHANGE_REFUSED_ACCOUNT)), f"{TWO_WAY_CHANNEL}: {EXCHANGE_REFUSAL}"),
    ],
    ids=["line-key", "unknown-account-key", "account-in-use-elsewhere"],
)
async def test_a_key_the_service_refuses_is_told_in_its_words_and_connects_nothing(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str], connect: tuple[str, str, dict[str, str]], refusal: str
) -> None:
    person = await holder(channel_accounts_stack, uniq)

    assert await refused_connect(person.api, *connect) == (400, refusal)

    assert await connections_of(person.api, connect[0]) == []


async def test_a_service_that_does_not_answer_the_connect_connects_nothing_and_no_key_is_told(
    channel_accounts_stack: TaiStack,
) -> None:
    connector, way, fields = _line(VERIFY_UNREACHABLE_KEY)

    await assert_connect_fails(channel_accounts_stack, connector, way, fields, logged=UNREACHABLE_TEXT)

    accounts = await connected_accounts(channel_accounts_stack.api(), connector)
    assert line_identity(VERIFY_UNREACHABLE_KEY) not in accounts


async def test_a_sign_up_the_service_refuses_is_told_in_its_words_and_connects_nothing(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await holder(channel_accounts_stack, uniq)

    ended = await sign_up(person.api, person.api, EXCHANGE_REFUSED_ACCOUNT, uniq("pin"))

    assert ended == (400, {"kind": "failed", "reason": EXCHANGE_REFUSAL})
    assert await connections_of(person.api, TWO_WAY_CHANNEL_CONNECTOR) == []


async def test_an_account_is_connected_once_whoever_connects_it_on_either_way(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    first, second = await holder(stack, uniq), await holder(stack, uniq)
    line_key, account = uniq("line-key"), uniq("account")
    await connect_line(first.api, line_key)
    await paste_account(first.api, account)

    for person in (first, second):
        api = person.on(stack, stack.port_b)
        line = await refused_connect(api, *_line(line_key))
        assert line == (409, f"{line_identity(line_key)} is already connected")
        pasted = await refused_connect(api, *_paste(account_key(account)))
        assert pasted == (409, f"{account} is already connected")
        signed_up = await sign_up(api, api, account, uniq("pin"))
        assert signed_up == (400, {"kind": "failed", "reason": f"{account} is already connected"})

    assert await connections_of(second.api, LINE_CONNECTOR) == []
    assert await connections_of(second.api, TWO_WAY_CHANNEL_CONNECTOR) == []
    assert len(decoded_records(stack, line_steps.after_connect_key(line_identity(line_key)))) == 1
    assert len(decoded_records(stack, two_way_steps.after_connect_key(account))) == 1


async def test_a_reconnect_keeps_the_connection_and_sets_the_account_up_with_the_new_credential(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    old_key, new_key = uniq("line-key"), uniq("line-key")
    account = line_identity(old_key)
    made = await connect_line(person.api, old_key)

    remade = await reconnect(person.on(stack, stack.port_b), made["connection_id"], {LINE_FIELD: new_key})

    assert (remade["connection_id"], remade["account_identity"]) == (made["connection_id"], account)
    assert decoded_records(stack, line_steps.after_connect_key(account)) == [
        {"connection_id": made["connection_id"], "credential": fingerprint(key)} for key in (old_key, new_key)
    ]


async def test_a_sign_up_done_again_keeps_the_connection_and_takes_the_new_pin_and_the_key_the_page_yields(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    on_a, on_b = person.on(stack, stack.port_a), person.on(stack, stack.port_b)
    account, pins, new_key = uniq("account"), [uniq("pin"), uniq("pin")], uniq("account-key")
    _, made = await sign_up(on_a, on_b, account, pins[0])

    started = await reconnect(on_b, made["connection_id"], {TWO_WAY_SIGNUP_FIELD: pins[1]})
    status, remade = await end_sign_up(on_a, started["authorize_url"], account, key=new_key)

    assert (status, remade["kind"], remade["connection_id"]) == (200, "success", made["connection_id"]), remade
    credentials = [fingerprint(key) for key in (account_key(account), new_key)]
    assert [exchanged["credential"] for exchanged in decoded_records(stack, exchange_key(account))] == credentials
    assert [
        (setup["connection_id"], setup["credential"], setup["setup_pin"])
        for setup in decoded_records(stack, two_way_steps.after_connect_key(account))
    ] == [
        (made["connection_id"], credential, fingerprint(pin)) for credential, pin in zip(credentials, pins, strict=True)
    ]


async def test_a_shared_line_is_in_everyone_s_list_until_it_is_unshared(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    admin, other = await holder(stack, uniq, role="admin"), await holder(stack, uniq)
    connection_id = await connect_shared(admin.api, LINE_CONNECTOR, LINE_WAY, {LINE_FIELD: uniq("line-key")})
    try:
        (seen,) = await connections_of(other.on(stack, stack.port_b), LINE_CONNECTOR)
        assert (seen["connection_id"], seen["visibility"]) == (connection_id, "shared")
        assert (seen["owner"], seen["values"]) == (admin.principal, None)

        await admin.api.post(f"/api/connections/{connection_id}/unshare")

        assert await connections_of(other.on(stack, stack.port_b), LINE_CONNECTOR) == []
    finally:
        await admin.api.delete(f"/api/connections/{connection_id}")


async def test_a_disconnected_line_is_served_no_more_and_its_account_connects_anew(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person, next_person = await holder(stack, uniq), await holder(stack, uniq)
    line_key = uniq("line-key")
    account = line_identity(line_key)
    made = await connect_line(person.api, line_key)

    ended = await person.api.delete(f"/api/connections/{made['connection_id']}")

    assert ended == {
        "connection_id": made["connection_id"],
        "vendor_revocation": "revoked",
        "vendor_status": None,
    }
    post = AccountPost(account=account, message_id=uniq("message"), client_address=uniq("sender"), text="hello")
    assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, post)).ended == "no_connection"
    anew = await connect_line(next_person.on(stack, stack.port_b), line_key)
    assert (anew["account_identity"], anew["owner"]) == (account, next_person.principal)
    assert anew["connection_id"] != made["connection_id"]
