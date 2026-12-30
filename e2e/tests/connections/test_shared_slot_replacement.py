"""The share's replacement of the deployment's shared connection of a ``one`` connector.

* On the discovered-servers profile (access control on, two administrators signed in): an administrator's
  share where another administrator's shared connection holds the slot — a working one, and a
  lapsed one hidden from every read — replaces it: its grant revoked at the fake sign-in service,
  the previous owner listing it ``private`` and ``revoked`` with the reason and its
  ``vendor_revocation``, the new one handed to a principal with none of their own, the previous
  owner refused naming their revoked one; a replaced record beside the private one its owner holds
  decides nothing — the private one handed out, the replaced one's reconnect refused the ``409``,
  ``holds_slot`` ``true`` on the one they hold and on the deployment's shared one, ``false`` on the
  replaced one, null on a ``many`` connector's record — and a setting naming it is refused as not
  shared; the shared one shared again is answered unchanged, no revoke sent.
* The owner's private slot a lapsed record of theirs holds, claimed at every write of another
  record of theirs as their private one — the replacement's write, the replaced record's reconnect,
  the unshare, a sub-services change's consent — the lapsed one revoked at the sign-in service and
  purged; the owner's connect refused the ``409`` while a record of theirs is listed; the consent
  beside a live holder refused the ``409`` before any sign-in.
* On the fixture stack: the owner's own share replacing their own shared connection the same, the
  row's ``vendor_revocation`` where the sign-in service refuses the revocation, the owner's use
  refused naming the replaced record until they reconnect it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL

from tai42_e2e.connections import (
    authorize,
    complete,
    connect_oauth,
    connections_of,
    disconnect_all,
    reconnect_oauth,
    set_vendor_app,
    start_connect,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import create_service_owner, mint_key_for
from tai42_e2e.manifests import CHANNEL_CONNECTOR, CONSENT_CONNECTOR, PAIR_CONNECTOR, TWO_WAY_CONNECTOR
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import display_name_of
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import call_as, refusal_text
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

from ._custom_support import Person, administrator, resolved, resolver_refusal


def _reasons(sharer: str, before: datetime) -> set[str]:
    """The reason a replacement between ``before`` and now writes: one of the two UTC dates it may fall on."""
    days = {before.date().isoformat(), datetime.now(UTC).date().isoformat()}
    return {f"replaced by {sharer}'s shared connection on {day}" for day in days}


async def _share(api: ApiClient, connection_id: str) -> dict[str, Any]:
    return await api.post(f"/api/connections/{connection_id}/share", json={"with": "*"})


async def _lapse(stack: TaiStack, connection_id: str) -> None:
    """Lapse ``connection_id``'s session: no read serves it, its slot stands."""
    async with stack.mcp(port=stack.port_a, auth=stack.auth_token) as mcp:
        await mcp.call_tool("e2e_lapse_connection", {"connection_id": connection_id})


async def _held_slots(api: ApiClient, connector_id: str) -> dict[str, bool | None]:
    """``holds_slot`` of each connection of ``connector_id`` the caller lists, by its id."""
    return {item["connection_id"]: item["holds_slot"] for item in await connections_of(api, connector_id)}


def _beside_409(shown: str) -> tuple[int, str]:
    """The refusal of a new credential on a connection beside its owner's private one."""
    return 409, f"you already have a connection for {shown}: disconnect one of them"


_DISCOVERED = pytest.mark.needs(
    "kind:accounts",
    "kind:connectors",
    "kind:identity",
    "mutable",
    "probe-tools",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
)


class _Administrator:
    """An administrator signed in on both replicas, and a key of theirs for the tool calls."""

    def __init__(self, stack: TaiStack, person: Person, name: str) -> None:
        self.principal = person.principal
        self.name = name
        self.raw = person.token
        self.api_a = person.api
        self.api_b = person.api.at(stack.origin(stack.port_b))


async def _administrator(stack: TaiStack, uniq: Callable[[str], str]) -> _Administrator:
    person = await administrator(stack, uniq)
    name = await display_name_of(stack.api(port=stack.port_a), person.principal)
    return _Administrator(stack, person, name)


@_DISCOVERED
@pytest.mark.timeout(300)
@pytest.mark.parametrize("lapsed", [False, True], ids=["working", "lapsed"])
async def test_an_administrators_share_replaces_another_administrators_shared_connection(
    discovered_connectors_stack: TaiStack,
    oauth_mcp_profile_server: OAuthMcpServer,
    uniq: Callable[[str], str],
    lapsed: bool,
) -> None:
    stack = discovered_connectors_stack
    server = oauth_mcp_profile_server
    root = stack.api(port=stack.port_a)
    first = await _administrator(stack, uniq)
    second = await _administrator(stack, uniq)
    _sharee_id, sharee_raw = await mint_key_for(root, uniq, await create_service_owner(root, uniq))

    replaced = await connect_oauth(first.api_a, first.api_b, PAIR_CONNECTOR)
    await _share(first.api_a, replaced)
    if lapsed:
        await _lapse(stack, replaced)
        assert replaced not in {item["connection_id"] for item in await connections_of(first.api_a, PAIR_CONNECTOR)}

    sharing = await connect_oauth(second.api_a, second.api_b, PAIR_CONNECTOR)
    revocations = len(server.counters().revocations)
    before = datetime.now(UTC)
    await _share(second.api_a, sharing)

    assert len(server.counters().revocations) == revocations + 1
    view = await first.api_a.get(f"/api/connections/{replaced}")
    assert (view["visibility"], view["state"], view["vendor_revocation"]) == ("private", "revoked", "revoked"), view
    assert view["state_text"] in _reasons(second.name, before), view
    assert await resolved(stack, sharee_raw, PAIR_CONNECTOR) == sharing
    refusal = await resolver_refusal(stack, first.raw, PAIR_CONNECTOR)
    assert "your connection for E2E Pair is revoked: reconnect it" in refusal, refusal

    # The shared one shared again is answered unchanged: the record as it was, no revoke sent.
    shared_view = await second.api_a.get(f"/api/connections/{sharing}")
    await _share(second.api_a, sharing)
    assert await second.api_a.get(f"/api/connections/{sharing}") == shared_view
    assert len(server.counters().revocations) == revocations + 1

    await first.api_a.delete(f"/api/connections/{replaced}")
    await second.api_a.delete(f"/api/connections/{sharing}")


@_DISCOVERED
@pytest.mark.timeout(300)
async def test_a_replaced_record_beside_its_owners_private_one_decides_nothing(
    discovered_connectors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    first = await _administrator(stack, uniq)
    second = await _administrator(stack, uniq)

    replaced = await connect_oauth(first.api_a, first.api_b, PAIR_CONNECTOR)
    await _share(first.api_a, replaced)
    own = await connect_oauth(first.api_a, first.api_b, PAIR_CONNECTOR)
    sharing = await connect_oauth(second.api_a, second.api_b, PAIR_CONNECTOR)
    await _share(second.api_a, sharing)

    assert await resolved(stack, first.raw, PAIR_CONNECTOR) == own
    response = await first.api_a.request_raw("POST", f"/api/connections/{replaced}/reconnect", json={})
    assert (response.status_code, response.json().get("error")) == _beside_409("E2E Pair")

    # The list read and the record read serve each record's slot as the slot's index holds it.
    listed = await _held_slots(first.api_a, PAIR_CONNECTOR)
    assert listed == {replaced: False, own: True, sharing: True}, listed
    for connection_id, holds_slot in listed.items():
        view = await first.api_a.get(f"/api/connections/{connection_id}")
        assert view["holds_slot"] is holds_slot, view
    channel = await start_connect(first.api_a, CHANNEL_CONNECTOR, way="account", fields={"account_token": "SENTINEL"})
    assert channel["holds_slot"] is None, channel
    assert (await first.api_a.get(f"/api/connections/{channel['connection_id']}"))["holds_slot"] is None
    await first.api_a.delete(f"/api/connections/{channel['connection_id']}")
    shared = {"setting": "E2E_CONNECTION", "connection_id": replaced}
    refusal = refusal_text(await call_as(stack, first.raw, "e2e_resolve_shared_connection", shared))
    assert f"connection {replaced} is not shared" in refusal, refusal

    for person in (first, second):
        await disconnect_all(person.api_a, PAIR_CONNECTOR, person.principal)


@_DISCOVERED
@pytest.mark.timeout(300)
async def test_a_replaced_records_write_purges_its_owners_lapsed_private_record_and_holds_the_slot(
    discovered_connectors_stack: TaiStack, oauth_mcp_profile_server: OAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    server = oauth_mcp_profile_server
    first = await _administrator(stack, uniq)
    second = await _administrator(stack, uniq)

    replaced = await connect_oauth(first.api_a, first.api_b, PAIR_CONNECTOR)
    await _share(first.api_a, replaced)
    lapsed = await connect_oauth(first.api_a, first.api_b, PAIR_CONNECTOR)
    await _lapse(stack, lapsed)
    sharing = await connect_oauth(second.api_a, second.api_b, PAIR_CONNECTOR)
    revocations = len(server.counters().revocations)
    await _share(second.api_a, sharing)

    # The replaced record's grant and the lapsed one's, each revoked at the sign-in service.
    assert len(server.counters().revocations) == revocations + 2
    assert await _held_slots(first.api_a, PAIR_CONNECTOR) == {replaced: True, sharing: True}
    response = await first.api_a.request_raw("DELETE", f"/api/connections/{lapsed}")
    assert response.status_code == 404, response.text
    assert await reconnect_oauth(first.api_a, first.api_b, replaced) == replaced

    for person in (first, second):
        await disconnect_all(person.api_a, PAIR_CONNECTOR, person.principal)


@_DISCOVERED
@pytest.mark.timeout(300)
async def test_a_replaced_record_beside_a_holder_that_lapsed_reconnects_purging_it(
    discovered_connectors_stack: TaiStack, oauth_mcp_profile_server: OAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    server = oauth_mcp_profile_server
    first = await _administrator(stack, uniq)
    second = await _administrator(stack, uniq)

    replaced = await connect_oauth(first.api_a, first.api_b, PAIR_CONNECTOR)
    await _share(first.api_a, replaced)
    own = await connect_oauth(first.api_a, first.api_b, PAIR_CONNECTOR)
    sharing = await connect_oauth(second.api_a, second.api_b, PAIR_CONNECTOR)
    await _share(second.api_a, sharing)
    await _lapse(stack, own)

    # The replaced record is the one its owner lists; their connect is refused naming it.
    assert await _held_slots(first.api_a, PAIR_CONNECTOR) == {replaced: False, sharing: True}
    response = await first.api_a.request_raw(
        "POST", "/api/connections/start", json={"connector_id": PAIR_CONNECTOR, "way": "signin"}
    )
    assert (response.status_code, response.json().get("error")) == (
        409,
        "you already have a connection for E2E Pair: reconnect it",
    )

    revocations = len(server.counters().revocations)
    assert await reconnect_oauth(first.api_a, first.api_b, replaced) == replaced
    assert len(server.counters().revocations) == revocations + 1
    assert await _held_slots(first.api_a, PAIR_CONNECTOR) == {replaced: True, sharing: True}

    for person in (first, second):
        await disconnect_all(person.api_a, PAIR_CONNECTOR, person.principal)


@_DISCOVERED
@pytest.mark.timeout(300)
async def test_the_owners_unshare_purges_their_lapsed_private_record_and_holds_the_slot(
    discovered_connectors_stack: TaiStack, oauth_mcp_profile_server: OAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    server = oauth_mcp_profile_server
    owner = await _administrator(stack, uniq)

    shared = await connect_oauth(owner.api_a, owner.api_b, PAIR_CONNECTOR)
    await _share(owner.api_a, shared)
    lapsed = await connect_oauth(owner.api_a, owner.api_b, PAIR_CONNECTOR)
    await _lapse(stack, lapsed)
    revocations = len(server.counters().revocations)
    unshared = await owner.api_a.post(f"/api/connections/{shared}/unshare")

    assert (unshared["visibility"], unshared["shared_with"]) == ("private", None), unshared
    assert len(server.counters().revocations) == revocations + 1
    assert await _held_slots(owner.api_a, PAIR_CONNECTOR) == {shared: True}
    view = await owner.api_a.get(f"/api/connections/{shared}")
    assert (view["visibility"], view["holds_slot"]) == ("private", True), view

    await disconnect_all(owner.api_a, PAIR_CONNECTOR, owner.principal)


@_DISCOVERED
@pytest.mark.timeout(300)
@pytest.mark.parametrize("holder", ["lapsed", "live"])
async def test_a_replaced_records_consent_claims_the_slot_a_lapsed_holder_held_and_meets_a_live_one(
    discovered_connectors_stack: TaiStack,
    oauth_mcp_profile_server: OAuthMcpServer,
    uniq: Callable[[str], str],
    holder: str,
) -> None:
    stack = discovered_connectors_stack
    server = oauth_mcp_profile_server
    first = await _administrator(stack, uniq)
    second = await _administrator(stack, uniq)

    replaced = await connect_oauth(first.api_a, first.api_b, CONSENT_CONNECTOR)
    await _share(first.api_a, replaced)
    own = await connect_oauth(first.api_a, first.api_b, CONSENT_CONNECTOR)
    sharing = await connect_oauth(second.api_a, second.api_b, CONSENT_CONNECTOR)
    await _share(second.api_a, sharing)
    path = f"/api/connections/{replaced}/sub-services"
    # Turning ``extra`` off is written inline and claims nothing; turning it on needs the consent.
    narrowed = await first.api_a.put(path, json={"enabled_sub_services": ["first"]})
    assert (narrowed["consent_required"], narrowed["enabled_sub_services"]) == (False, ["first"]), narrowed

    if holder == "live":
        authorizations = len(server.counters().authorizations)
        response = await first.api_a.request_raw("PUT", path, json={"enabled_sub_services": ["first", "extra"]})
        assert (response.status_code, response.json().get("error")) == _beside_409("E2E Consent")
        assert len(server.counters().authorizations) == authorizations
        assert await _held_slots(first.api_a, CONSENT_CONNECTOR) == {replaced: False, own: True, sharing: True}
    else:
        await _lapse(stack, own)
        widened = await first.api_a.put(path, json={"enabled_sub_services": ["first", "extra"]})
        assert widened["consent_required"], widened
        revocations = len(server.counters().revocations)
        status, completed = await complete(first.api_b, await authorize(widened["authorize_url"]))
        assert (status, completed["kind"]) == (200, "success"), completed
        assert len(server.counters().revocations) == revocations + 1
        assert await _held_slots(first.api_a, CONSENT_CONNECTOR) == {replaced: True, sharing: True}
        view = await first.api_a.get(f"/api/connections/{replaced}")
        assert sorted(view["enabled_sub_services"]) == ["extra", "first"], view

    for person in (first, second):
        await disconnect_all(person.api_a, CONSENT_CONNECTOR, person.principal)


@pytest.mark.needs(
    "kind:connectors",
    "mutable",
    "probe-tools",
    "helper:idp",
    "topology:replicas",
    "setting:manifest:connectors=e2e_twoway",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
)
async def test_the_owners_own_share_replaces_their_own_shared_connection(
    connections_stack: TaiStack, oauth_idp: OAuthIdp
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    await set_vendor_app(api_a, TWO_WAY_CONNECTOR, oauth_idp.base_url)
    await disconnect_all(api_a, TWO_WAY_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    replaced = await connect_oauth(api_a, api_b, TWO_WAY_CONNECTOR, way="signin")
    await _share(api_a, replaced)
    own = await start_connect(api_a, TWO_WAY_CONNECTOR, way="key", fields={"e2e_api_key": "SENTINEL"})

    oauth_idp.set_refuse_revocation(True)
    try:
        await _share(api_a, own["connection_id"])
    finally:
        oauth_idp.set_refuse_revocation(False)

    view = await api_a.get(f"/api/connections/{replaced}")
    assert (view["visibility"], view["state"], view["vendor_revocation"]) == ("private", "revoked", "failed"), view
    assert view["state_text"].startswith("replaced by "), view
    refusal = await resolver_refusal(connections_stack, None, TWO_WAY_CONNECTOR)
    assert "your connection for E2E Two Ways is revoked: reconnect it" in refusal, refusal

    assert await reconnect_oauth(api_a, api_b, replaced, way="signin") == replaced
    assert await resolved(connections_stack, None, TWO_WAY_CONNECTOR) == replaced

    await disconnect_all(api_a, TWO_WAY_CONNECTOR, DEPLOYMENT_PRINCIPAL)
