"""A connector's ``external`` way and the steps its item's plugin registered, run at each act on its connections.

The fake channel item's connector is connected on the item's own page, which ends the flow with the account it is
told, or by a form that names the account. ``exchange`` makes the page's credential and ``verify`` accepts the
form's, each naming the account, and ``after_connect`` checks the connection before the write. A refusal of a
step is what the person reads, and writes nothing: no connection at a connect, no change at a reconnect. An
account is connected once: a second connect of a connected one is refused before ``after_connect`` runs, and
of two at once the later write is refused. ``revoke`` runs over the connection a disconnect ends, before it is
gone, and at no reconnect and no refused act; whatever it answers, the connection goes. The page's way is
offered while the deployment sets the setting it names.

A call is given the credential the page's flow made: its access token, or its fields where it has no token, to
its expiry where it has one, and past it the call is refused. A plugin whose service refuses the credential at a
call writes it on the connection: the owner is told, and the next call is refused with the cause.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import pytest

from tai42_e2e.connections import (
    authorize,
    complete,
    connections_of,
    connector_directory,
    start_connect,
)
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import call_as, refusal_text
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.connection_steps import (
    AFTER_CONNECT_REFUSAL,
    AFTER_CONNECT_REFUSED_ACCOUNT,
    EXCHANGE_REFUSAL,
    EXCHANGE_REFUSED_ACCOUNT,
    EXPIRING_ACCOUNT,
    FIELD_ALONE_ACCOUNT,
    RACING_ACCOUNT,
    REVOKE_FAILED_ACCOUNT,
    REVOKE_FAILURE,
    REVOKE_SKIPPED_ACCOUNT,
    UNNAMED_ACCOUNT,
    VERIFIED_DETAIL,
    VERIFY_REFUSAL,
    VERIFY_REFUSED_ACCOUNT,
    after_connect_key,
    revoke_key,
)
from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_kinds.names import (
    EXTERNAL_CHANNEL,
    EXTERNAL_CONNECTOR,
    EXTERNAL_FORM_FIELD,
    EXTERNAL_FORM_WAY,
    EXTERNAL_WAY,
    EXTERNAL_WAY_SETTING,
)

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "mutable",
    "store:redis",
    "topology:replicas",
    "setting:manifest:connectors=e2e_external",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
)


async def _at_the_page(started: dict[str, Any], account: str) -> dict[str, str]:
    """The redirect the way's page ends the ``started`` flow with, told ``account``."""
    return await authorize(f"{started['authorize_url']}&{urlencode({'account': account})}")


async def _connect(start_api: ApiClient, complete_api: ApiClient, account: str) -> tuple[int, dict[str, Any]]:
    """Connect ``account``, started on one replica and completed on another: the completion's status and body."""
    started = await start_connect(start_api, EXTERNAL_CONNECTOR, way=EXTERNAL_WAY)
    return await complete(complete_api, await _at_the_page(started, account))


async def _connect_by_form(api: ApiClient, account: str) -> dict[str, Any]:
    """Connect ``account`` by the connector's form: the connection made."""
    return await start_connect(api, EXTERNAL_CONNECTOR, way=EXTERNAL_FORM_WAY, fields={EXTERNAL_FORM_FIELD: account})


async def _refused_by_form(api: ApiClient, account: str) -> tuple[int, str]:
    """The status and the error a connect of ``account`` by the connector's form is refused with."""
    body = {
        "connector_id": EXTERNAL_CONNECTOR,
        "way": EXTERNAL_FORM_WAY,
        "fields": {EXTERNAL_FORM_FIELD: account},
    }
    return await refusal_of(api, "POST", "/api/connections/start", json=body)


async def _connection(stack: TaiStack, account: str) -> str:
    """The connection of ``account`` made at the way's page."""
    status, connected = await _connect(stack.api(port=stack.port_a), stack.api(port=stack.port_b), account)
    assert (status, connected["kind"]) == (200, "success"), connected
    return str(connected["connection_id"])


async def _call(stack: TaiStack, port: int, tool: str, **arguments: str) -> dict[str, Any]:
    async with stack.mcp(port=port) as mcp:
        return (await mcp.call_tool(tool, arguments)).data


async def _refused_call(stack: TaiStack, port: int, connection_id: str) -> str:
    """The text a call acting as ``connection_id`` is refused with."""
    return refusal_text(await call_as(stack, None, _IN_HAND, {"connection": connection_id}, port=port))


async def _accounts(api: ApiClient) -> list[str]:
    return [item["account_identity"] for item in await connections_of(api, EXTERNAL_CONNECTOR)]


#: The tool that answers the credential its call was given.
_IN_HAND = "e2e_external_credential_in_hand"

#: The account each step refuses, and what the person reads.
_REFUSALS = pytest.mark.parametrize(
    ("account", "reason"),
    [
        (EXCHANGE_REFUSED_ACCOUNT, EXCHANGE_REFUSAL),
        (AFTER_CONNECT_REFUSED_ACCOUNT, f"{EXTERNAL_CHANNEL}: {AFTER_CONNECT_REFUSAL}"),
    ],
    ids=["exchange", "after-connect"],
)


@_REFUSALS
async def test_a_step_s_refusal_at_a_connect_is_read_and_makes_no_connection(
    connections_stack: TaiStack, account: str, reason: str
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)

    assert await _connect(api_a, api_b, account) == (400, {"kind": "failed", "reason": reason})

    assert account not in await _accounts(api_a)


@_REFUSALS
async def test_a_step_s_refusal_at_a_reconnect_is_read_and_leaves_the_connection_as_it_was(
    connections_stack: TaiStack, uniq: Callable[[str], str], account: str, reason: str
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    status, connected = await _connect(api_a, api_b, uniq("account"))
    assert (status, connected["kind"]) == (200, "success"), connected
    path = f"/api/connections/{connected['connection_id']}"
    before = await api_a.get(path)

    started = await api_a.post(f"{path}/reconnect", json={})
    refused = await complete(api_b, await _at_the_page(started, account))

    assert refused == (400, {"kind": "failed", "reason": reason})
    assert await api_a.get(path) == before


async def test_a_second_connect_of_a_connected_account_is_refused_before_after_connect(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    account = uniq("account")
    status, connected = await _connect(api_a, api_b, account)
    assert (status, connected["kind"]) == (200, "success"), connected
    assert len(connections_stack.records(after_connect_key(account))) == 1

    refused = await _connect(api_b, api_a, account)

    assert refused == (400, {"kind": "failed", "reason": f"{account} is already connected"})
    assert len(connections_stack.records(after_connect_key(account))) == 1
    assert (await _accounts(api_a)).count(account) == 1


async def test_of_two_connects_of_an_account_at_once_one_is_refused_at_the_write(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    account = f"{RACING_ACCOUNT}{uniq('account')}"

    answers = await asyncio.gather(_connect(api_a, api_b, account), _connect(api_b, api_a, account))

    # Each passed the account's check and its ``after_connect`` before either was written.
    assert len(connections_stack.records(after_connect_key(account))) == 2
    (written,) = [body for status, body in answers if status == 200]
    (refused,) = [body for status, body in answers if status == 400]
    assert refused == {"kind": "failed", "reason": f"{account} is already connected"}
    held = [item for item in await connections_of(api_a, EXTERNAL_CONNECTOR) if item["account_identity"] == account]
    assert [item["connection_id"] for item in held] == [written["connection_id"]]


async def test_verify_names_the_account_of_a_form_s_connection_and_adds_to_its_details(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    account, other = uniq("account"), uniq("account")
    unnamed = await _connect_by_form(api_a, UNNAMED_ACCOUNT)
    assert (unnamed["account_identity"], unnamed["details"]) == (None, {}), unnamed
    path = f"/api/connections/{unnamed['connection_id']}"

    # The identity is written on a connection that holds none, and kept once it holds one.
    for given in (account, other):
        await api_a.post(f"{path}/reconnect", json={"fields": {EXTERNAL_FORM_FIELD: given}})
        remade = await api_b.get(path)
        assert (remade["account_identity"], remade["details"]) == (account, {VERIFIED_DETAIL: given}), remade

    made = await _connect_by_form(api_b, other)
    assert (made["account_identity"], made["details"]) == (other, {VERIFIED_DETAIL: other}), made


async def test_a_verify_refusal_is_read_and_writes_nothing(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    refusal = (400, f"{EXTERNAL_CHANNEL}: {VERIFY_REFUSAL}")

    assert await _refused_by_form(api_a, VERIFY_REFUSED_ACCOUNT) == refusal
    assert VERIFY_REFUSED_ACCOUNT not in await _accounts(api_a)

    made = await _connect_by_form(api_a, uniq("account"))
    path = f"/api/connections/{made['connection_id']}"
    before = await api_a.get(path)
    fields = {EXTERNAL_FORM_FIELD: VERIFY_REFUSED_ACCOUNT}
    assert await refusal_of(api_b, "POST", f"{path}/reconnect", json={"fields": fields}) == refusal
    assert await api_a.get(path) == before

    assert connections_stack.records(after_connect_key(VERIFY_REFUSED_ACCOUNT)) == []


async def test_a_form_s_connect_of_the_account_verify_names_is_refused_where_it_is_connected(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    account = uniq("account")
    await _connect_by_form(api_a, account)

    assert await _refused_by_form(api_b, account) == (409, f"{account} is already connected")

    assert len(connections_stack.records(after_connect_key(account))) == 1
    assert (await _accounts(api_a)).count(account) == 1
    assert connections_stack.records(revoke_key(account)) == []


@pytest.mark.parametrize(
    ("starts_with", "vendor_revocation"),
    [("", "revoked"), (REVOKE_SKIPPED_ACCOUNT, "skipped"), (REVOKE_FAILED_ACCOUNT, "failed")],
    ids=["returns", "answers-skipped", "raises"],
)
async def test_a_disconnect_runs_revoke_over_the_connection_and_removes_it_whatever_it_answers(
    connections_stack: TaiStack, uniq: Callable[[str], str], starts_with: str, vendor_revocation: str
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    account = f"{starts_with}{uniq('account')}"
    status, connected = await _connect(api_a, api_b, account)
    assert (status, connected["kind"]) == (200, "success"), connected
    connection_id = connected["connection_id"]

    ended = await api_a.delete(f"/api/connections/{connection_id}")

    assert ended == {"connection_id": connection_id, "vendor_revocation": vendor_revocation, "vendor_status": None}
    (run,) = connections_stack.records(revoke_key(account))
    assert json.loads(run) == {"connection_id": connection_id, "stands": True}
    assert account not in await _accounts(api_b)
    if vendor_revocation == "failed":
        serve_log = connections_stack.process("serve-a").log_path
        failure = f"the revoke step of connector {EXTERNAL_CONNECTOR} failed on connection {connection_id}"

        async def cause_logged() -> bool:
            _, told, after = serve_log.read_text(encoding="utf-8", errors="replace").partition(failure)
            return bool(told) and REVOKE_FAILURE in after

        await wait_for_async(cause_logged, deadline=10.0, message=f"no {failure!r} with its cause in the serve log")


async def test_revoke_runs_at_no_reconnect_and_no_refused_act(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    left, held = uniq("account"), uniq("account")
    made = await _connect_by_form(api_a, left)
    path = f"/api/connections/{made['connection_id']}"

    await api_a.post(f"{path}/reconnect", json={"fields": {EXTERNAL_FORM_FIELD: held}})
    refusal = (400, f"{EXTERNAL_CHANNEL}: {AFTER_CONNECT_REFUSAL}")
    assert await _refused_by_form(api_b, AFTER_CONNECT_REFUSED_ACCOUNT) == refusal
    assert [connections_stack.records(revoke_key(each)) for each in (left, held, AFTER_CONNECT_REFUSED_ACCOUNT)] == [
        [],
        [],
        [],
    ]

    # The disconnect lets go of the credential the connection holds, never of the one a reconnect replaced.
    assert (await api_b.delete(path))["vendor_revocation"] == "revoked"
    assert connections_stack.records(revoke_key(left)) == []
    assert len(connections_stack.records(revoke_key(held))) == 1


@pytest.mark.needs("probe-tools")
@pytest.mark.parametrize("starts_with", ["", FIELD_ALONE_ACCOUNT], ids=["access-token", "field-alone"])
async def test_a_call_is_given_the_credential_the_page_s_flow_made(
    connections_stack: TaiStack, uniq: Callable[[str], str], starts_with: str
) -> None:
    account = f"{starts_with}{uniq('account')}"
    connection_id = await _connection(connections_stack, account)

    given = await _call(connections_stack, connections_stack.port_a, _IN_HAND, connection=connection_id)

    secret = fingerprint(account)
    assert given == {
        "id": connection_id,
        "connector_id": EXTERNAL_CONNECTOR,
        "way": EXTERNAL_WAY,
        "shared": False,
        "access_token": None if starts_with else secret,
        "fields": {EXTERNAL_FORM_FIELD: secret} if starts_with else {},
    }


@pytest.mark.needs("probe-tools")
async def test_a_credential_with_an_expiry_is_used_to_it_and_refused_past_it(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = connections_stack
    account = f"{EXPIRING_ACCOUNT}{uniq('account')}"
    connection_id = await _connection(stack, account)
    given = await _call(stack, stack.port_a, _IN_HAND, connection=connection_id)
    assert given["access_token"] == fingerprint(account), given

    await _call(stack, stack.port_a, "e2e_age_connection_token", connection_id=connection_id)

    cause = "the sign-in could not be renewed: the credential has no refresh token"
    for port in (stack.port_a, stack.port_b):
        assert f"your connection for {EXTERNAL_CHANNEL}: {cause}" in await _refused_call(stack, port, connection_id)
    view = await stack.api(port=stack.port_a).get(f"/api/connections/{connection_id}")
    assert (view["state"], view["state_text"]) == ("error", cause), view


@pytest.mark.needs("probe-tools", "store:redis")
async def test_a_credential_the_service_refuses_at_a_call_is_told_to_its_owner_and_refused_until_a_reconnect(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    account, cause = uniq("account"), f"the service refused this account ({uniq('cause')})"
    connection_id = await _connection(stack, account)

    written = await _call(stack, stack.port_a, "e2e_external_credential_refused", connection=connection_id, text=cause)
    assert written == {"written": connection_id}

    path = f"/api/connections/{connection_id}"
    view = await api.get(path)
    assert (view["state"], view["state_text"]) == ("error", cause), view
    refusal = await _refused_call(stack, stack.port_b, connection_id)
    assert f"your connection for {EXTERNAL_CHANNEL}: {cause}" in refusal
    told = [each["message"] for each in (await api.get("/api/notifications"))["notifications"]]
    assert [each for each in told if cause in each] == [f"{EXTERNAL_CHANNEL} · {account}: {cause}"]

    started = await api.post(f"{path}/reconnect", json={})
    status, reconnected = await complete(api, await _at_the_page(started, account))
    assert (status, reconnected["connection_id"]) == (200, connection_id), reconnected
    given = await _call(stack, stack.port_b, _IN_HAND, connection=connection_id)
    assert given["access_token"] == fingerprint(account), given


@pytest.mark.needs("process:restart")
async def test_the_way_is_offered_while_the_deployment_sets_its_setting(connections_stack: TaiStack) -> None:
    api = connections_stack.api(port=connections_stack.port_a)
    way, form = (await connector_directory(api))[EXTERNAL_CONNECTOR]["ways"]
    assert (way["id"], way["kind"], way["fields"]) == (EXTERNAL_WAY, "external", []), way
    assert (form["id"], form["kind"]) == (EXTERNAL_FORM_WAY, "form"), form

    with deployment_settings(connections_stack, {EXTERNAL_WAY_SETTING: ""}):
        assert (await connector_directory(api))[EXTERNAL_CONNECTOR]["ways"] == [form]
        body = {"connector_id": EXTERNAL_CONNECTOR, "way": EXTERNAL_WAY}
        assert await refusal_of(api, "POST", "/api/connections/start", json=body) == (
            400,
            f"{EXTERNAL_WAY} is not a way of connector {EXTERNAL_CONNECTOR}",
        )

    assert "authorize_url" in await start_connect(api, EXTERNAL_CONNECTOR, way=EXTERNAL_WAY)
