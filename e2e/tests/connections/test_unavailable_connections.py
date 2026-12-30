"""A connection whose connector its person may not use, and the acts that end a connector's connections.

* The maker's edit of the server, the maker's delete, and an item's uninstall, through a server and with ``--offline``,
  each end every connection themselves: the record revoked with the act's text, its secrets let go of, one already
  revoked left as it was.
* A connection of a connector that is gone is unshared and ended by its owner, never shared or made again.
* A connection stands ``connected`` but unavailable while its connector is unshared from its owner or disabled, the
  maker's own among them, and is served again once that is undone.
* A connector reached through a shared preset alone is connected and served, until the preset is unshared.
* An administrator's shared connection, the connector unshared from them, serves whoever still reaches the connector.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from tai42_contract.manifest import MCPConfig
from tai42_contract.plugins import PluginItem, PluginItemKind, PluginSpec
from tai42_skeleton.marketplace.environments.layout import BuildInput

from tai42_e2e.binaries import tai_bin
from tai42_e2e.child_env import child_env
from tai42_e2e.connections import (
    connect_oauth,
    connect_shared,
    connections_of,
    connector_directory,
    create_connector,
    start_connect,
)
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests import KEYED_CONNECTOR, PAIR_CONNECTOR, discovered_fixture_connectors
from tai42_e2e.plugin_layer import record_install_row
from tai42_e2e.principals import disable_principal, enable_principal
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.started_servers import started
from tai42_e2e.tai_cli import cli_declined
from tai42_e2e.team_things import act_on_team_thing, out_of_reach
from tai42_e2e.tool_calls import answer_of, call_as, wait_served
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

from ._custom_support import (
    KEY_CREDENTIAL,
    KEY_FIELD,
    KEY_WAY,
    HeaderMcpServer,
    Person,
    administrator,
    resolved,
    resolver_refusal,
)

pytestmark = pytest.mark.needs("kind:connectors", "kind:identity", "kind:accounts", "mutable", "probe-tools")

_KEYED_WAY = "key"
_KEYED_FIELD = "e2e_api_key"
_UNINSTALL_SECONDS = 300.0


@pytest.fixture
def other_key_server() -> Iterator[HeaderMcpServer]:
    yield from started(HeaderMcpServer())


def _editor(stack: TaiStack, uniq: Callable[[str], str]) -> Person:
    key = person_key(stack, uniq)
    return Person(key.owner_id, key.api(stack.base_url()), key.token)


async def _connected(api: ApiClient, connector_id: str, value: str = "key-value") -> str:
    """Connect a custom connector of one key; the connection's id."""
    made = await start_connect(api, connector_id, way=KEY_WAY, fields={KEY_FIELD: value})
    return str(made["connection_id"])


async def _connection(api: ApiClient, connection_id: str) -> dict[str, Any]:
    return await api.get(f"/api/connections/{connection_id}")


def _ended(view: dict[str, Any]) -> tuple[str, str, bool]:
    return view["state"], view["state_text"], view["holds_slot"]


async def _assert_unavailable(stack: TaiStack, person: Person, connection_id: str, shown: str, reason: str) -> None:
    """``person``'s own connection stands ``connected`` and is refused with ``reason``, by its view and the resolver."""
    listed = await person.api.get("/api/connections")
    (view,) = [item for item in listed["items"] if item["connection_id"] == connection_id]
    assert (view["state"], view["unavailable"]) == ("connected", reason), view
    assert listed["unhealthy"] == 1, listed
    whose = "the shared" if view["visibility"] == "shared" else "your"
    text = await resolver_refusal(stack, person.token, view["connector_id"])
    assert f"{whose} connection for {shown}: {reason}" in text, text


async def _assert_only_unshared(owner: Person, connection_id: str, connector_id: str) -> None:
    """``owner``'s ended shared connection of a connector that is gone: unshared, but not made again or shared."""
    gone = (404, out_of_reach("connector", connector_id))
    path = f"/api/connections/{connection_id}"
    assert await refusal_of(owner.api, "POST", f"{path}/reconnect", json={}) == gone
    unshared = await owner.api.post(f"{path}/unshare")
    assert (unshared["visibility"], unshared["shared_with"]) == ("private", None), unshared
    assert await refusal_of(owner.api, "POST", f"{path}/share", json={"with": "*"}) == gone
    view = await _connection(owner.api, connection_id)
    assert (view["visibility"], view["state"], view["unavailable"]) == ("private", "revoked", gone[1]), view


# -- the maker's edit and delete --------------------------------------------------------------------


@pytest.mark.needs("topology:replicas")
@pytest.mark.timeout(300)
async def test_an_edit_of_the_server_ends_its_connections_and_a_new_one_is_made(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    key_server: HeaderMcpServer,
    other_key_server: HeaderMcpServer,
    uniq: Callable[[str], str],
) -> None:
    stack = discovered_connectors_stack
    person = await administrator(stack, uniq)
    made = await create_connector(root, uniq("edited"), key_server.url, KEY_CREDENTIAL, **{"with": [person.principal]})
    connector = made["id"]
    connections = [(root, await _connected(root, connector)), (person.api, await _connected(person.api, connector))]
    assert await resolved(stack, person.token, connector) == connections[1][1]

    edit = {"display_name": "Moved Server", "definition": {"url": other_key_server.url}}
    assert (await root.put(f"/api/connectors/{connector}", json=edit))["revoked_connections"] == 2
    for api, connection in connections:
        view = await _connection(api, connection)
        assert _ended(view) == ("revoked", "Moved Server was changed", False), view
        assert (view["unavailable"], view["vendor_revocation"]) == (None, None), view
    text = await resolver_refusal(stack, person.token, connector)
    assert "you have no connection for Moved Server: connect it" in text, text
    assert not any("key-value" in str(request) for request in other_key_server.requests)

    again = await _connected(person.api, connector, "new-value")
    assert await resolved(stack, person.token, connector) == again


@pytest.mark.needs("topology:replicas")
@pytest.mark.timeout(300)
async def test_a_delete_ends_the_connections_it_leaves_with_their_owners(
    discovered_connectors_stack: TaiStack, root: ApiClient, key_server: HeaderMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    sharer, person = await administrator(stack, uniq), await administrator(stack, uniq)
    made = await create_connector(
        root, uniq("deleted"), key_server.url, KEY_CREDENTIAL, **{"with": [sharer.principal, person.principal]}
    )
    connector = made["id"]
    shared = await connect_shared(sharer.api, connector, KEY_WAY, {KEY_FIELD: "shared-value"})
    own = await _connected(person.api, connector)
    assert (await root.delete(f"/api/connectors/{connector}"))["revoked_connections"] == 2

    text = f"{made['display_name']} does not exist (deleted)"
    for owner, connection in ((sharer, shared), (person, own)):
        view = await _connection(owner.api, connection)
        assert _ended(view) == ("revoked", text, False), view
        assert view["unavailable"] == out_of_reach("connector", connector), view
        assert out_of_reach("connector", connector) in await resolver_refusal(stack, owner.token, connector)
    # Another's shared connection leaves the list with its connector.
    assert [item["connection_id"] for item in await connections_of(person.api, connector)] == [own]
    await _assert_only_unshared(sharer, shared, connector)
    await person.api.delete(f"/api/connections/{own}")
    assert await connections_of(person.api, connector) == []


# -- the uninstall ---------------------------------------------------------------------------------


def _record_the_install(stack: TaiStack, oauth_mcp_base_url: str, connector_id: str) -> str:
    """Record the item shipping the installed connector ``connector_id`` as an install had; its ref."""
    (installed,) = [
        each for each in discovered_fixture_connectors(oauth_mcp_base_url) if each.connector.id == connector_id
    ]
    description = f"The item that ships {connector_id}."
    # An item whose connector serves no sub-service names a server of its own.
    server = None if installed.connector.sub_services else MCPConfig(url=f"{oauth_mcp_base_url}/mcp")
    spec = PluginSpec(
        spec_version=1,
        namespace="tai42",
        name=connector_id.replace("_", "-"),
        display_name=installed.display_name,
        version="0.1.0",
        description=description,
        license="Apache-2.0",
        categories=["dev-tools"],
        provides=[
            PluginItem(
                kind=PluginItemKind.MCP_SERVER,
                name=connector_id,
                mcp=server,
                description=description,
                connector=installed.connector,
            )
        ],
    )
    ref = f"{spec.namespace}/{spec.name}"
    built_from = BuildInput(ref=ref, package=spec.name, version=spec.version, source="spec", sha256=None)
    record_install_row(stack.resources, built_from, yaml.safe_dump(spec.model_dump(mode="json", exclude_none=True)))
    return ref


@pytest.mark.needs("kind:marketplace_store", "topology:replicas")
@pytest.mark.timeout(300)
async def test_an_uninstall_ends_every_connection_but_one_already_revoked(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    oauth_mcp_profile_server: OAuthMcpServer,
    uniq: Callable[[str], str],
) -> None:
    stack = discovered_connectors_stack
    ref = _record_the_install(stack, oauth_mcp_profile_server.base_url, KEYED_CONNECTOR)
    sharer, person, editor = await administrator(stack, uniq), await administrator(stack, uniq), _editor(stack, uniq)
    fields = {_KEYED_FIELD: "keyed-value"}
    revoked = (await start_connect(editor.api, KEYED_CONNECTOR, way=_KEYED_WAY, fields=fields))["connection_id"]
    await disable_principal(root, editor.principal)
    await enable_principal(root, editor.principal)
    before = await _connection(editor.api, revoked)
    assert before["state"] == "revoked", before
    shared = await connect_shared(sharer.api, KEYED_CONNECTOR, _KEYED_WAY, fields)
    own = (await start_connect(person.api, KEYED_CONNECTOR, way=_KEYED_WAY, fields=fields))["connection_id"]
    # The editor's revoked connection holds their slot, so the shared one does not serve them.
    refusal = await resolver_refusal(stack, editor.token, KEYED_CONNECTOR)
    assert "your connection for E2E Keyed is revoked: reconnect it" in refusal, refusal

    receipt = await root.post("/api/marketplace/uninstall", json={"ref": ref})
    assert receipt["connectors_ended"] == [
        {
            "connector_id": KEYED_CONNECTOR,
            "display_name": "E2E Keyed",
            "noun": {"one": "connection", "many": "connections"},
            "revoked_connections": 2,
        }
    ], receipt
    assert KEYED_CONNECTOR not in await connector_directory(root)
    for owner, connection in ((sharer, shared), (person, own)):
        view = await _connection(owner.api, connection)
        assert _ended(view) == ("revoked", "E2E Keyed does not exist (deleted)", False), view
        assert view["unavailable"] == out_of_reach("connector", KEYED_CONNECTOR), view
    after = await _connection(editor.api, revoked)
    assert (after["state"], after["state_text"]) == ("revoked", before["state_text"]), after
    for each in (sharer, person, editor):
        assert out_of_reach("connector", KEYED_CONNECTOR) in await resolver_refusal(stack, each.token, KEYED_CONNECTOR)
    await _assert_only_unshared(sharer, shared, KEYED_CONNECTOR)


def _uninstall_offline(
    stack: TaiStack, home: Path, ref: str, *options: str, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``tai marketplace uninstall --offline`` on the deployment's own environment, with no server named."""
    return subprocess.run(
        [tai_bin(), "--json", "marketplace", "uninstall", "--offline", ref, *options],
        env={**child_env(stack, str(home), "serve-a"), "HOME": str(home)},
        cwd=home,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=_UNINSTALL_SECONDS,
    )


@pytest.mark.needs(
    "kind:marketplace_store",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "process",
    "process:restart",
    "cli",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
)
@pytest.mark.timeout(480)
async def test_an_offline_uninstall_lets_go_of_the_grants_before_it_returns(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    oauth_mcp_profile_server: OAuthMcpServer,
    tmp_path: Path,
) -> None:
    stack = discovered_connectors_stack
    service = oauth_mcp_profile_server
    ref = _record_the_install(stack, service.base_url, PAIR_CONNECTOR)
    connection = await connect_oauth(root, stack.api(port=stack.port_b), PAIR_CONNECTOR)

    printed = cli_declined(_uninstall_offline(stack, tmp_path, ref, stdin="n\n"))
    assert "This revokes 1 connection\n" in printed, printed
    assert f"Uninstall {ref}?" in printed, printed
    assert (await _connection(root, connection))["state"] == "connected"

    revocations = len(service.counters().revocations)
    ran = _uninstall_offline(stack, tmp_path, ref, "--yes")
    assert ran.returncode == 0, ran
    receipt = json.loads(ran.stdout)
    assert [(each["connector_id"], each["revoked_connections"]) for each in receipt["connectors_ended"]] == [
        (PAIR_CONNECTOR, 1)
    ], receipt
    assert receipt["notes"][-1] == "a server loads the uninstall on its next start", receipt
    assert len(service.counters().revocations) > revocations
    view = await _connection(root, connection)
    assert _ended(view) == ("revoked", "E2E Pair does not exist (deleted)", False), view
    assert view["vendor_revocation"] == "revoked", view

    for server in ("serve-a", "serve-b"):
        stack.restart(server)
    assert PAIR_CONNECTOR not in await connector_directory(root)
    assert (await _connection(root, connection))["unavailable"] == out_of_reach("connector", PAIR_CONNECTOR)
    assert out_of_reach("connector", PAIR_CONNECTOR) in await resolver_refusal(stack, stack.auth_token, PAIR_CONNECTOR)


# -- a connector its connection's owner may not use -------------------------------------------------


@pytest.mark.needs("setting:seeded-access-control")
@pytest.mark.timeout(300)
async def test_a_connection_is_unavailable_while_its_connector_is_unshared_or_disabled(
    ownership_stack: TaiStack, key_server: HeaderMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    maker, person = _editor(stack, uniq), _editor(stack, uniq)
    sharing = {"with": [person.principal]}
    made = await create_connector(maker.api, uniq("reach"), key_server.url, KEY_CREDENTIAL, **sharing)
    connector, shown = made["id"], made["display_name"]
    makers, persons = await _connected(maker.api, connector), await _connected(person.api, connector)

    await maker.api.post(f"/api/connectors/{connector}/unshare")
    await _assert_unavailable(stack, person, persons, shown, out_of_reach("connector", connector))
    assert await resolved(stack, maker.token, connector) == makers
    await maker.api.post(f"/api/connectors/{connector}/share", json=sharing)
    assert (await _connection(person.api, persons))["unavailable"] is None
    assert await resolved(stack, person.token, connector) == persons

    disabled = f"connector {connector} is disabled"
    # An administrator disables a private connector alone; its owner shares it again while it is disabled.
    await maker.api.post(f"/api/connectors/{connector}/unshare")
    await act_on_team_thing(stack.api(), "connectors", connector, "disable")
    await maker.api.post(f"/api/connectors/{connector}/share", json=sharing)
    for owner, connection in ((maker, makers), (person, persons)):
        await _assert_unavailable(stack, owner, connection, shown, disabled)
        path = f"/api/connections/{connection}/reconnect"
        assert await refusal_of(owner.api, "POST", path, json={"fields": {KEY_FIELD: "again"}}) == (409, disabled)
    await act_on_team_thing(stack.api(), "connectors", connector, "enable")
    assert await resolved(stack, maker.token, connector) == makers
    assert await resolved(stack, person.token, connector) == persons


@pytest.mark.needs("setting:seeded-access-control", "kind:versioning")
@pytest.mark.timeout(300)
async def test_a_connector_reached_through_a_preset_serves_the_connection_until_the_preset_is_unshared(
    ownership_stack: TaiStack, key_server: HeaderMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    maker, person = _editor(stack, uniq), _editor(stack, uniq)
    name, preset = uniq("held"), uniq("holder")
    made = await create_connector(maker.api, name, key_server.url, KEY_CREDENTIAL)
    connector = made["id"]
    await _connected(maker.api, connector, "maker-value")
    await wait_served(stack, f"{name}__echo", token=maker.token)
    body = {
        "name": preset,
        "base_tool": f"{name}__echo",
        "description": "a held tool",
        "fixed_kwargs": {"payload": "held"},
    }
    await maker.api.post("/api/presets", json=body)
    assert connector not in await connector_directory(person.api)
    await maker.api.post(f"/api/presets/{preset}/share", json={"with": [person.principal]})

    view = (await connector_directory(person.api))[connector]
    assert view["connectable"] is True, view
    connection = await _connected(person.api, connector, "person-value")
    assert (await _connection(person.api, connection))["unavailable"] is None
    assert await resolved(stack, person.token, connector) == connection
    assert answer_of(await call_as(stack, person.token, preset)) == {"echoed": "held"}
    assert key_server.requests[-1]["x-api-key"] == "Key person-value"

    await maker.api.post(f"/api/presets/{preset}/unshare")
    assert connector not in await connector_directory(person.api)
    await _assert_unavailable(stack, person, connection, made["display_name"], out_of_reach("connector", connector))


@pytest.mark.needs("setting:seeded-access-control")
@pytest.mark.timeout(300)
async def test_a_shared_connection_serves_who_reaches_its_connector_and_not_its_owner_unshared_from_it(
    ownership_stack: TaiStack, key_server: HeaderMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    maker, person, sharer = _editor(stack, uniq), _editor(stack, uniq), await administrator(stack, uniq)
    sharing = {"with": [person.principal, sharer.principal]}
    made = await create_connector(maker.api, uniq("shared"), key_server.url, KEY_CREDENTIAL, **sharing)
    connector = made["id"]
    shared = await connect_shared(sharer.api, connector, KEY_WAY, {KEY_FIELD: "shared-value"})
    assert await resolved(stack, person.token, connector) == shared

    await maker.api.post(f"/api/connectors/{connector}/share", json={"with": [person.principal]})
    assert await resolved(stack, person.token, connector) == shared
    (seen,) = await connections_of(person.api, connector)
    assert (seen["connection_id"], seen["owner"], seen["unavailable"]) == (shared, sharer.principal, None), seen
    await _assert_unavailable(stack, sharer, shared, made["display_name"], out_of_reach("connector", connector))
