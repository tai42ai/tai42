"""Descriptor-only (``source='spec'``) item install lifecycle. Opt-in:
collects only with ``TAI_E2E_MARKETPLACE=1``.

iota and kappa are yml-only ``mcp-server`` items that each ship a connector — iota's one
``oauth`` way with its sign-in declared, kappa's one ``form`` way of two fields. Neither
ships a package, so the registry classifies them ``source='spec'`` (the raw
``tai-plugin.yml`` at the tag is the artifact) and the installer writes only the item's
manifest row — its installed connector, whose server is mounted from it — with no pip, no plugin
environment, no migrations and no install-time env. This module drives that end to end:

* iota: the install carries ``package=null`` / ``pip_output=null`` and lists the connector
  in ``GET /api/connectors``; the row is ``source='spec'`` /
  ``delivery='descriptor'`` with the yml sha256 on the registry version; the vendor app is
  set on it after the install; the uninstall removes the connector, its mounted server and
  the vendor app; update 0.1.0→0.2.0 surfaces the new scope; the CLI door installs
  and ``--dry-run`` lists no ``required_env``.
* kappa: installs with no env dialog, its connector lists, and a connect with the values
  the person supplies launches the managed stdio MCP server and reflects one back; the uninstall
  says how many connections it revokes, asks, and revokes them.
* upsilon: uses the connector kappa ships, and its install without kappa is refused.

The registry these cases run against is the harness's pinned tai-marketplace commit
(``_MARKETPLACE_PIN``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.catalog_seed import seed_iota_listing, seed_kappa_listing, seed_upsilon_listing
from tai42_e2e.connections import connector_directory, set_vendor_app, start_connect, vendor_app_path
from tai42_e2e.fixture_catalog import (
    IOTA_CONNECTOR_ID,
    IOTA_NAME,
    IOTA_REF,
    IOTA_SCOPE_V2_ADDED,
    IOTA_VERSION_V1,
    IOTA_VERSION_V2,
    KAPPA_CONFIG_FIELD_REQUIRED,
    KAPPA_CONFIG_FIELD_SECRET,
    KAPPA_CONNECTOR_ID,
    KAPPA_REF,
    UPSILON_NAME,
    UPSILON_REF,
    render_iota_descriptor,
)
from tai42_e2e.httpapi import refusal_of
from tai42_e2e.marketplace import MarketplaceService
from tai42_e2e.marketplace_installed import installed_refs
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.pkgsource import FixturePackageIndex
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_declined, run_tai
from tai42_e2e.team_things import out_of_reach
from tai42_e2e_waiting import wait_for_async

from ._market_support import FIXTURE_INDEX_LEG, cli_env, ok_json, persisted_manifest, run_cli

pytestmark = [
    FIXTURE_INDEX_LEG,
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:marketplace_store",
        "kind:connectors",
        "helper:registry",
        "helper:package-index",
        "setting:MARKETPLACE_URL",
    ),
]


def _manifest_connector_ids(stack: TaiStack) -> set[str]:
    """The connector ids of the persisted manifest's ``connectors`` entries — the rows an
    install of an item shipping a connector appends and its uninstall removes."""
    entries = persisted_manifest(stack).get("connectors") or []
    return {entry["connector"]["id"] for entry in entries}


async def _mounted(stack: TaiStack, title: str) -> bool:
    """Whether the MCP status knows a server ``title``, bound or failed."""
    status = await stack.api().get("/api/mcp-status")
    return title in status["bound"] or title in {row["title"] for row in status["failed"]}


def _ended(receipt: dict[str, Any]) -> list[tuple[str, int]]:
    """Each connector an uninstall's receipt says it ended, with how many of its connections it revoked."""
    return [(ended["connector_id"], ended["revoked_connections"]) for ended in receipt["connectors_ended"]]


@pytest.fixture
async def descriptor_cleanup(marketplace_connectors_stack: TaiStack) -> AsyncIterator[list[str]]:
    """A per-test uninstall ledger: every descriptor ref appended is best-effort
    uninstalled on teardown, so an aborted spec never leaves an item's connector in the shared
    stack's manifest to cascade into the next test (a descriptor install builds no plugin
    environment, so no environment check would catch it)."""
    refs: list[str] = []
    try:
        yield refs
    finally:
        for ref in reversed(refs):
            with contextlib.suppress(Exception):
                await marketplace_connectors_stack.api().post("/api/marketplace/uninstall", json={"ref": ref})


@pytest.fixture(scope="module")
def iota_seeded(
    marketplace_service: MarketplaceService, package_index: FixturePackageIndex, oauth_idp: OAuthIdp
) -> str:
    """Publish both iota versions (0.1.0, then 0.2.0 adding a scope) into this module's
    registry, rendered against the module's OAuth/MCP stub. Returns the stub base so a
    leg can recompute the exact bytes the registry digested.

    A SYNC module-scoped fixture driving the async seed through ``asyncio.run`` — the
    harness convention for module-scoped seeding (see ``marketplace_service`` /
    ``zeta_catalog`` in conftest): a module-scoped ``async def`` fixture would demand a
    module-scoped asyncio loop the suite does not configure."""
    asyncio.run(seed_iota_listing(marketplace_service, package_index, oauth_idp.base_url))
    return oauth_idp.base_url


@pytest.mark.needs("mutable", "helper:idp", "files")
async def test_install_iota_with_no_env_lists_its_connector_and_attributes_spec(
    iota_seeded: str,
    marketplace_connectors_stack: TaiStack,
    marketplace_service: MarketplaceService,
    descriptor_cleanup: list[str],
) -> None:
    stack = marketplace_connectors_stack
    idp_base = iota_seeded

    # Precondition: iota's connector is neither listed nor in the manifest.
    assert IOTA_CONNECTOR_ID not in await connector_directory(stack.api())
    assert IOTA_CONNECTOR_ID not in _manifest_connector_ids(stack)

    # The install takes no env: the item names no client; its vendor app is set after it.
    descriptor_cleanup.append(IOTA_REF)
    result = await stack.api().post("/api/marketplace/install", json={"ref": IOTA_REF, "version": IOTA_VERSION_V1})
    # A descriptor-only install runs no pip: package and pip_output are null.
    assert result["package"] is None, result
    assert result["pip_output"] is None, result

    connector = (await connector_directory(stack.api()))[IOTA_CONNECTOR_ID]
    assert connector["source"] == {"kind": "marketplace", "item": IOTA_NAME, "plugin": IOTA_NAME}, connector
    assert [(way["id"], way["kind"]) for way in connector["ways"]] == [("signin", "oauth")], connector
    assert IOTA_CONNECTOR_ID in _manifest_connector_ids(stack)
    assert await _mounted(stack, IOTA_CONNECTOR_ID)

    vendor_app = await set_vendor_app(stack.api(), IOTA_CONNECTOR_ID)
    assert (vendor_app["issuer"], vendor_app["secret_set"]) == (idp_base, True), vendor_app

    # Attribution: source='spec', delivery='descriptor'.
    row = (await installed_refs(stack.api()))[IOTA_REF]
    assert row["source"] == "spec", row
    assert row["delivery"] == "descriptor", row

    # The registry version carries the sha256 of the EXACT rendered bytes it digested.
    versions = (await marketplace_service.api.get(f"/api/v1/plugins/{IOTA_REF}/versions"))["versions"]
    by_version = {v["version"]: v for v in versions}
    expected_sha = hashlib.sha256(render_iota_descriptor(idp_base, IOTA_VERSION_V1).encode("utf-8")).hexdigest()
    assert by_version[IOTA_VERSION_V1]["sha256"] == expected_sha, by_version[IOTA_VERSION_V1]

    # Uninstall: the connector, its mounted server and its vendor app go with the item.
    descriptor_cleanup.remove(IOTA_REF)
    receipt = await stack.api().post("/api/marketplace/uninstall", json={"ref": IOTA_REF})
    assert _ended(receipt) == [(IOTA_CONNECTOR_ID, 0)], receipt
    assert IOTA_CONNECTOR_ID not in await connector_directory(stack.api())
    assert IOTA_CONNECTOR_ID not in _manifest_connector_ids(stack)
    assert not await _mounted(stack, IOTA_CONNECTOR_ID)
    assert IOTA_REF not in await installed_refs(stack.api())
    gone = await stack.api().request_raw("GET", vendor_app_path(IOTA_CONNECTOR_ID))
    assert gone.status_code == 404, gone.text


@pytest.mark.needs("mutable", "helper:idp")
async def test_update_iota_surfaces_the_new_scope(
    iota_seeded: str, marketplace_connectors_stack: TaiStack, descriptor_cleanup: list[str]
) -> None:
    stack = marketplace_connectors_stack

    descriptor_cleanup.append(IOTA_REF)
    await stack.api().post("/api/marketplace/install", json={"ref": IOTA_REF, "version": IOTA_VERSION_V1})
    scopes = (await connector_directory(stack.api()))[IOTA_CONNECTOR_ID]["sub_services"][0]["scopes"]
    assert IOTA_SCOPE_V2_ADDED not in scopes, scopes

    # Update to 0.2.0: the new scope becomes visible on the listed connector (the item's
    # connector was replaced in the manifest and re-registered on reload).
    await stack.api().post("/api/marketplace/update", json={"ref": IOTA_REF, "version": IOTA_VERSION_V2})
    row = (await installed_refs(stack.api()))[IOTA_REF]
    assert row["version"] == IOTA_VERSION_V2, row
    updated = (await connector_directory(stack.api()))[IOTA_CONNECTOR_ID]
    assert IOTA_SCOPE_V2_ADDED in updated["sub_services"][0]["scopes"], updated


@pytest.mark.needs("mutable", "helper:idp", "files", "cli")
async def test_cli_install_and_dry_run(
    iota_seeded: str, marketplace_connectors_stack: TaiStack, descriptor_cleanup: list[str], tmp_path: Path
) -> None:
    stack = marketplace_connectors_stack
    env = cli_env(stack, tmp_path / "home")

    # --dry-run lists the server-computed required_env without installing: the item asks none.
    dry = ok_json(run_cli(env, "install", IOTA_REF, "--version", IOTA_VERSION_V1, "--dry-run"))
    assert dry["required_env"] == [], dry
    assert dry["delivery"] == "descriptor", dry
    assert IOTA_CONNECTOR_ID not in _manifest_connector_ids(stack)

    # The CLI door installs by ref.
    descriptor_cleanup.append(IOTA_REF)
    ok_json(run_cli(env, "install", IOTA_REF, "--version", IOTA_VERSION_V1))
    assert IOTA_CONNECTOR_ID in await connector_directory(stack.api())


# ---- kappa: a form way, no env dialog, connects with the person's values ----------


@pytest.fixture(scope="module")
def kappa_seeded(marketplace_service: MarketplaceService, package_index: FixturePackageIndex) -> None:
    """Publish the kappa descriptor-only item into this module's registry,
    launching the managed stdio MCP server with the SUT interpreter.

    A SYNC module-scoped fixture driving the async seed through ``asyncio.run`` (the
    harness convention for module-scoped seeding), not a module-scoped ``async def``
    fixture the suite has no module-scoped asyncio loop for."""
    asyncio.run(seed_kappa_listing(marketplace_service, package_index, sys.executable))


@pytest.mark.needs("mutable", "setting:TAI_PLUGINS_DIR", "helper:fixture-stdio-mcp-server")
@pytest.mark.usefixtures("kappa_seeded")
async def test_kappa_installs_with_no_env_and_connects_with_its_fields(
    marketplace_connectors_stack: TaiStack, descriptor_cleanup: list[str]
) -> None:
    stack = marketplace_connectors_stack

    # The install preview reports no required env.
    preview = await stack.api().post("/api/marketplace/install/preview", json={"ref": KAPPA_REF})
    assert preview["required_env"] == [], preview
    assert preview["delivery"] == "descriptor", preview

    # Installs with NO env dialog (no env body at all) and lists its connector.
    descriptor_cleanup.append(KAPPA_REF)
    result = await stack.api().post("/api/marketplace/install", json={"ref": KAPPA_REF})
    assert result["package"] is None, result
    assert result["pip_output"] is None, result
    assert KAPPA_CONNECTOR_ID in await connector_directory(stack.api())

    # Connect with the form way's values: they reach the managed server's stdio env on the
    # connector's mounted server, and its reflect_env tool reads one back.
    alpha_value = "kappa-alpha-value"
    connected = await start_connect(
        stack.api(),
        KAPPA_CONNECTOR_ID,
        way="config",
        fields={KAPPA_CONFIG_FIELD_REQUIRED: alpha_value, KAPPA_CONFIG_FIELD_SECRET: "kappa-beta-value"},
    )
    reflect_tool = f"{KAPPA_CONNECTOR_ID}__reflect_env"

    async def reflects() -> bool:
        async with stack.mcp() as mcp:
            if reflect_tool not in await mcp.tool_names():
                return False
            result = await mcp.call_tool(reflect_tool, {"key": KAPPA_CONFIG_FIELD_REQUIRED}, raise_on_error=False)
        if result.is_error:
            return False
        payload = result.data if result.data is not None else result.structured_content
        return isinstance(payload, dict) and payload.get("value") == alpha_value

    await wait_for_async(
        reflects, deadline=45.0, message=f"kappa managed tool {reflect_tool!r} never reflected the connection's value"
    )

    await stack.api().delete(f"/api/connections/{connected['connection_id']}")


@pytest.mark.needs("mutable", "helper:fixture-stdio-mcp-server", "cli")
@pytest.mark.usefixtures("kappa_seeded")
async def test_the_uninstall_says_what_it_revokes_and_ends_the_connection(
    marketplace_connectors_stack: TaiStack, descriptor_cleanup: list[str], tmp_path: Path
) -> None:
    stack = marketplace_connectors_stack
    api = stack.api()
    descriptor_cleanup.append(KAPPA_REF)
    await api.post("/api/marketplace/install", json={"ref": KAPPA_REF})
    connected = await start_connect(
        api, KAPPA_CONNECTOR_ID, way="config", fields={KAPPA_CONFIG_FIELD_REQUIRED: "kappa-alpha-value"}
    )
    connection = f"/api/connections/{connected['connection_id']}"

    # The command asks before it revokes a connection; a no leaves the plugin installed and the connection served.
    asked = run_tai(
        stack.origin(stack.port_a),
        "sk-e2e-cli-not-a-real-key",
        tmp_path,
        "marketplace",
        "uninstall",
        KAPPA_REF,
        json_flag=False,
        stdin="n\n",
    )
    printed = cli_declined(asked)
    assert "This revokes 1 connection\n" in printed, printed
    assert f"Uninstall {KAPPA_REF}?" in printed, printed
    assert KAPPA_REF in await installed_refs(api)
    assert (await api.get(connection))["state"] == "connected"

    receipt = ok_json(run_cli(cli_env(stack, tmp_path / "home"), "uninstall", KAPPA_REF, "--yes"))
    descriptor_cleanup.remove(KAPPA_REF)
    assert _ended(receipt) == [(KAPPA_CONNECTOR_ID, 1)], receipt
    assert KAPPA_REF not in await installed_refs(api)
    assert KAPPA_CONNECTOR_ID not in await connector_directory(api)
    assert not await _mounted(stack, KAPPA_CONNECTOR_ID)

    # The record stays its owner's: revoked with the reason, not to be reconnected, theirs to remove.
    ended = await api.get(connection)
    assert (ended["state"], ended["state_text"]) == ("revoked", "Kappa does not exist (deleted)"), ended
    assert await refusal_of(api, "POST", f"{connection}/reconnect", json={}) == (
        404,
        out_of_reach("connector", KAPPA_CONNECTOR_ID),
    )
    await api.delete(connection)
    assert (await api.request_raw("GET", connection)).status_code == 404


# ---- upsilon: uses the connector another listing ships ----------------------------


@pytest.fixture(scope="module")
def upsilon_seeded(marketplace_service: MarketplaceService, package_index: FixturePackageIndex) -> None:
    """Publish the upsilon descriptor-only item into this module's registry, seeded as the others are."""
    asyncio.run(seed_upsilon_listing(marketplace_service, package_index, sys.executable))


@pytest.mark.usefixtures("upsilon_seeded")
async def test_an_item_using_a_connector_no_installed_item_ships_is_refused_naming_it(
    marketplace_connectors_stack: TaiStack, descriptor_cleanup: list[str]
) -> None:
    stack = marketplace_connectors_stack
    assert KAPPA_CONNECTOR_ID not in _manifest_connector_ids(stack)

    descriptor_cleanup.append(UPSILON_REF)
    refused = await refusal_of(stack.api(), "POST", "/api/marketplace/install", json={"ref": UPSILON_REF})

    names_none = f"uses_connector {KAPPA_CONNECTOR_ID} names no connector an installed item ships"
    assert refused == (400, f"plugin item {UPSILON_NAME}: {names_none}")
    assert UPSILON_REF not in await installed_refs(stack.api())
    assert not await _mounted(stack, UPSILON_NAME)
