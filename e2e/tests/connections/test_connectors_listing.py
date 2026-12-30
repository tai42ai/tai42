"""The connectors a caller reads, on two replicas: one list every reader asks, each in their own reach.

Over a server a test stops at will, so a read and a bind that needed it would fail: an act on a connector reaches both
replicas and writes no manifest, the list and the tools are read with the server down, and a connector deleted is
restored from the backup's section with its settings and its kept listing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tai42_e2e import Infra
from tai42_e2e.connections import connections_of, connector_directory
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.managed_mcp import ManagedHttpMcpServer
from tai42_e2e.manifests import build_ownership_stack
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing, out_of_reach, team_things_rows

from ._connector_reach_support import (
    PONG,
    Connector,
    answered,
    as_key,
    booted_reach_stack,
    connect,
    connected_connector,
    listed_tools,
    make_connector,
    refused,
    replicas,
    share,
    tools_settled,
    unshare,
)

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "mutable",
    "process",
    "setting:managed-mcp-server",
    "setting:router:backup",
    "topology:replicas",
)

_KIND = "connectors"


# -- fixtures --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp) -> Iterator[TaiStack]:
    yield from booted_reach_stack(
        infra, tmp_path_factory.mktemp("connectors-listing"), build_ownership_stack, oauth_idp
    )


# -- helpers ---------------------------------------------------------------------------------------


def _out_of_reach(connector: Connector) -> tuple[int, str]:
    return 404, out_of_reach("connector", connector.id)


async def _exported(admin: ApiClient, connector: Connector) -> dict[str, Any]:
    """The backup of ``connector`` alone: the whole section's document, less every other connector's rows."""
    response = await admin.request_raw("POST", "/api/backup/export", json={"sections": [_KIND]})
    assert response.status_code == 200, response.text
    document = response.json()
    section = document["sections"][_KIND]
    own = {rows: [row for row in section[rows] if row["connector_id"] == connector.id] for rows in section}
    assert {rows: len(found) for rows, found in own.items()} == {"connectors": 1, "settings": 1, "listings": 1}
    return {**document, "sections": {_KIND: own}}


async def _imported(admin: ApiClient, document: dict[str, Any], mode: str) -> dict[str, Any]:
    """The section's report of an import of ``document`` under ``mode``."""
    body = {"document": document, "sections": [_KIND], "mode": mode}
    return (await admin.post("/api/backup/import", json=body))["sections"][_KIND]


def _counts(report: dict[str, Any]) -> tuple[int, int, int]:
    return report["created"], report["updated"], report["details"]["skipped_existing"]


# -- the list --------------------------------------------------------------------------------------


async def test_each_reader_lists_the_installed_connectors_and_the_custom_ones_in_their_reach(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, sharee, admin = person_key(stack, uniq), person_key(stack, uniq), stack.api()
    api = as_key(stack, maker)
    connector = await make_connector(api, uniq("own"), served.url)

    async def reads(present: set[str]) -> None:
        for port in replicas(stack):
            readers = {
                "maker": as_key(stack, maker, port),
                "sharee": as_key(stack, sharee, port),
                "admin": stack.api(port),
            }
            for who, reader in readers.items():
                directory = await connector_directory(reader)
                assert (connector.id in directory) is (who in present), (port, who)
                assert any(view["source"]["kind"] == "marketplace" for view in directory.values()), (port, who)

    await reads({"maker"})
    for outsider in (as_key(stack, sharee), admin):
        assert await refusal_of(outsider, "GET", connector.path) == _out_of_reach(connector)
    assert [row["name"] for row in await team_things_rows(admin, owners=[maker.owner_id], kind=_KIND)] == [connector.id]

    await share(api, connector.path, sharee)
    await reads({"maker", "sharee"})
    mine = (await connector_directory(api))[connector.id]
    theirs = (await connector_directory(as_key(stack, sharee)))[connector.id]
    assert (mine["name"], mine["source"]["owner"], mine["source"]["mine"]) == (connector.name, maker.owner_id, True)
    assert mine["source"]["shared_with"] == [sharee.owner_id]
    assert mine["exclude_tools"] == []
    assert (theirs["name"], theirs["source"]["owner"], theirs["source"]["mine"]) == (
        connector.name,
        maker.owner_id,
        False,
    )
    assert theirs["exclude_tools"] is None

    await unshare(api, connector.path)
    await reads({"maker"})


async def test_a_connector_is_read_by_its_id_and_by_its_name(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker = person_key(stack, uniq)
    connector = await make_connector(as_key(stack, maker), uniq("own"), served.url)

    assert connector.id.startswith(f"{connector.name}_")
    for port in replicas(stack):
        api = as_key(stack, maker, port)
        assert await api.get(f"/api/connectors/{connector.name}") == await api.get(connector.path)


async def test_a_disabled_connector_is_its_makers_to_read_and_nobodys_to_use(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, sharee, admin = person_key(stack, uniq), person_key(stack, uniq), stack.api()
    connector = await connected_connector(stack, maker, uniq("own"), served)
    await share(as_key(stack, maker), connector.path, sharee)
    await tools_settled(stack, sharee, present={connector.ping})

    # An administrator disables a private connector alone; its owner shares it again while it is disabled.
    await unshare(as_key(stack, maker), connector.path)
    await act_on_team_thing(admin, _KIND, connector.id, "disable")
    await share(as_key(stack, maker), connector.path, sharee)

    for port in replicas(stack):
        view = await as_key(stack, maker, port).get(connector.path)
        assert view["source"]["enabled"] is False
        assert connector.id not in await connector_directory(as_key(stack, sharee, port))
        refusal = await refusal_of(as_key(stack, sharee, port), "GET", connector.path)
        assert refusal == (409, f"connector {connector.id} is disabled")
        for key in (maker, sharee):
            assert connector.ping not in await listed_tools(stack, key, port)
            assert f"unknown tool: {connector.ping}" in await refused(stack, key, connector.ping, port=port)

    await act_on_team_thing(admin, _KIND, connector.id, "enable")
    for port in replicas(stack):
        assert await answered(stack, maker, connector.ping, port=port) == PONG
        assert connector.ping in await listed_tools(stack, sharee, port)


# -- an act's reach and cost -----------------------------------------------------------------------


async def test_a_create_an_edit_and_a_delete_reach_both_replicas_and_write_no_manifest(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker = person_key(stack, uniq)
    on_a, on_b = (as_key(stack, maker, port) for port in replicas(stack))
    manifest = await stack.api().get("/api/manifest/preserved")
    standing = await connected_connector(stack, maker, uniq("kept"), served)
    connector = await connected_connector(stack, maker, uniq("own"), served)

    await on_b.put(connector.path, json={"display_name": "Renamed on the other replica", "exclude_tools": ["echo"]})
    await tools_settled(stack, maker, present={connector.ping}, absent={connector.tool("echo")})
    view = await on_a.get(connector.path)
    assert view["display_name"] == "Renamed on the other replica"
    offered = {tool["name"]: tool["offered"] for tool in view["tools"]}
    assert (offered["ping"], offered["echo"]) == (True, False)

    assert await on_a.delete(connector.path) == {"revoked_connections": 1}
    await tools_settled(stack, maker, present={standing.ping, standing.tool("echo")}, absent={connector.ping})
    for api in (on_a, on_b):
        directory = await connector_directory(api)
        assert standing.id in directory
        assert connector.id not in directory
    assert await stack.api().get("/api/manifest/preserved") == manifest


async def test_the_list_the_detail_and_the_tools_are_read_with_the_server_down(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker = person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    before = await as_key(stack, maker).get(connector.path)
    served.kill()

    for port in replicas(stack):
        api = as_key(stack, maker, port)
        assert connector.id in await connector_directory(api)
        assert await api.get(connector.path) == before
        assert connector.ping in await api.get("/api/tools")
        assert connector.ping in await listed_tools(stack, maker, port)
    assert connector.ping in {tool["served_name"] for tool in before["tools"]}


# -- the restore -----------------------------------------------------------------------------------


async def test_a_deleted_connector_is_restored_and_served_again_from_its_kept_listing(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, admin = person_key(stack, uniq), stack.api()
    api = as_key(stack, maker)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    await api.put(connector.path, json={"exclude_tools": ["echo"]})
    await tools_settled(stack, maker, absent={connector.tool("echo")})
    before = await api.get(connector.path)
    document = await _exported(admin, connector)
    await api.delete(connector.path)
    await tools_settled(stack, maker, absent={connector.ping})
    served.kill()

    report = await _imported(admin, document, "skip")

    assert report["errors"] == []
    assert _counts(report) == (3, 0, 0)
    await tools_settled(stack, maker, present={connector.ping}, absent={connector.tool("echo")})
    for port in replicas(stack):
        assert await as_key(stack, maker, port).get(connector.path) == before
    # The section holds no connection: the one the delete ended stays so, and the maker connects again.
    assert [row["state"] for row in await connections_of(api, connector.id)] == ["revoked"]
    served.start()
    await served.wait_serving()
    await connect(api, connector)
    assert await answered(stack, maker, connector.ping, port=stack.port_b) == PONG


async def test_a_restore_leaves_or_replaces_a_standing_connector_as_its_mode_says(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, admin = person_key(stack, uniq), stack.api()
    api = as_key(stack, maker)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    await api.put(connector.path, json={"exclude_tools": ["echo"]})
    document = await _exported(admin, connector)
    await api.put(connector.path, json={"display_name": "Edited since", "exclude_tools": []})
    await tools_settled(stack, maker, present={connector.tool("echo")})

    left = await _imported(admin, document, "skip")
    assert (left["errors"], _counts(left)) == ([], (0, 0, 3))
    assert (await api.get(connector.path))["display_name"] == "Edited since"

    replaced = await _imported(admin, document, "overwrite")
    assert (replaced["errors"], _counts(replaced)) == ([], (0, 3, 0))
    await tools_settled(stack, maker, present={connector.ping}, absent={connector.tool("echo")})
    for port in replicas(stack):
        view = await as_key(stack, maker, port).get(connector.path)
        assert (view["display_name"], view["exclude_tools"]) == (f"Server {connector.name}", ["echo"])


async def test_a_restored_connector_whose_name_was_taken_since_is_reported_with_its_rows(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, other, admin = person_key(stack, uniq), person_key(stack, uniq), stack.api()
    connector = await connected_connector(stack, maker, uniq("own"), served)
    await as_key(stack, maker).put(connector.path, json={"exclude_tools": ["echo"]})
    document = await _exported(admin, connector)
    await as_key(stack, maker).delete(connector.path)
    taker = await make_connector(as_key(stack, other), connector.name, served.url)

    report = await _imported(admin, document, "skip")

    assert _counts(report) == (0, 0, 0)
    assert report["errors"] == [
        f"connector '{connector.id}': {connector.name} is taken by connector {connector.name}",
        f"settings of connector '{connector.id}', server 'default': connector '{connector.id}' is not restored",
        f"listing '{connector.id}': connector '{connector.id}' is not restored",
    ]
    assert connector.id not in await connector_directory(as_key(stack, maker))
    assert taker.id in await connector_directory(as_key(stack, other))
