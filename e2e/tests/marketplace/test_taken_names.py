"""The names a marketplace listing takes in the one list of tools' and connectors' names. Opt-in: collects only with
``TAI_E2E_MARKETPLACE=1``.

An install or an update writes a connector's id, one name per sub-service of a connector with several, and the title
of each ``mcp`` entry. A name another holder has refuses it, naming that holder, and nothing is written; an update asks
for none of the names the installed version holds itself.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest

from tai42_e2e.catalog_seed import seed_tau_listing
from tai42_e2e.connections import UNSERVED_MCP_URL, connector_directory, create_connector
from tai42_e2e.fixture_catalog import (
    TAU_CONNECTOR_ID,
    TAU_MCP_PREFIX,
    TAU_MCP_TOOL,
    TAU_REF,
    TAU_SUB_SERVICE_V2_ADDED,
    TAU_SUB_SERVICES_V1,
    TAU_VERSION_V1,
    TAU_VERSION_V2,
)
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.marketplace import MarketplaceService
from tai42_e2e.marketplace_installed import installed_refs
from tai42_e2e.pkgsource import FixturePackageIndex
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

from ._market_support import FIXTURE_INDEX_LEG, MarketInstaller, persisted_manifest, probe_payload

pytestmark = [
    FIXTURE_INDEX_LEG,
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:marketplace_store",
        "kind:connectors",
        "kind:versioning",
        "mutable",
        "probe-tools",
        "files",
        "helper:registry",
        "helper:package-index",
        "helper:fixture-stdio-mcp-server",
        "setting:MARKETPLACE_URL",
    ),
]

_ADDED_NAME = f"{TAU_CONNECTOR_ID}_{TAU_SUB_SERVICE_V2_ADDED}"

# Holds a name while its block runs, and yields how a refusal names the holder.
Hold = Callable[[ApiClient, str], AbstractAsyncContextManager[str]]


# -- fixtures and holders --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stack(marketplace_connectors_stack: TaiStack) -> TaiStack:
    return marketplace_connectors_stack


@pytest.fixture(scope="module", autouse=True)
def tau_seeded(marketplace_service: MarketplaceService, package_index: FixturePackageIndex) -> None:
    """Both versions of the tau listing, published into this module's registry."""
    asyncio.run(seed_tau_listing(marketplace_service, package_index, sys.executable))


@asynccontextmanager
async def _connector(api: ApiClient, name: str) -> AsyncIterator[str]:
    created = await create_connector(api, name, UNSERVED_MCP_URL)
    try:
        yield f"connector {name}"
    finally:
        await api.delete(f"/api/connectors/{created['id']}")


@asynccontextmanager
async def _preset(api: ApiClient, name: str) -> AsyncIterator[str]:
    body = {"name": name, "base_tool": "e2e_echo", "description": "a saved call", "fixed_kwargs": {"payload": name}}
    await api.post("/api/presets", json=body)
    try:
        yield f"preset {name}"
    finally:
        await api.delete(f"/api/presets/{name}")


@asynccontextmanager
async def _manifest_entry(api: ApiClient, name: str) -> AsyncIterator[str]:
    # Typed another way than the listing types its own, and served under the same name.
    title = name.replace("_", "-").title()
    config = {"type": "stdio", "command": sys.executable, "args": ["-m", "tai42_e2e_fixtures.managed_mcp_server"]}
    await api.post("/api/mcp-config/entries", json={"entries": [{"title": title, "config": config}]})
    try:
        yield f"the manifest entry {title}"
    finally:
        await api.delete(f"/api/mcp-config/entries/{title}")


# -- helpers ---------------------------------------------------------------------------------------


async def _sub_services(api: ApiClient) -> set[str]:
    """The sub-services the installed connector's view lists."""
    return {sub["id"] for sub in (await connector_directory(api))[TAU_CONNECTOR_ID]["sub_services"]}


async def _probe_serves(stack: TaiStack) -> bool:
    """Whether the listing's ``mcp`` entry serves its server's ``ping`` over MCP."""
    async with stack.mcp() as mcp:
        if TAU_MCP_TOOL not in await mcp.tool_names():
            return False
        result = await mcp.call_tool(TAU_MCP_TOOL, {}, raise_on_error=False)
    return not result.is_error and probe_payload(result) == {"ok": "pong"}


async def _wait_probe_serves(stack: TaiStack) -> None:
    async def serves() -> bool:
        return await _probe_serves(stack)

    await wait_for_async(serves, deadline=45.0, message=f"{TAU_MCP_TOOL} never answered over MCP")


# -- the install -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "hold"),
    [
        pytest.param(TAU_CONNECTOR_ID, _connector, id="connector-id-held-by-a-connector"),
        pytest.param(f"{TAU_CONNECTOR_ID}_{TAU_SUB_SERVICES_V1[-1]}", _preset, id="sub-service-held-by-a-preset"),
        pytest.param(TAU_MCP_PREFIX, _manifest_entry, id="mcp-title-held-by-a-manifest-entry"),
    ],
)
async def test_an_install_is_refused_a_name_another_holder_has(stack: TaiStack, name: str, hold: Hold) -> None:
    api = stack.api()
    async with hold(api, name) as holder:
        manifest = persisted_manifest(stack)
        body = {"ref": TAU_REF, "version": TAU_VERSION_V1}

        refusal = await refusal_of(api, "POST", "/api/marketplace/install", json=body)

        assert refusal == (409, f"{name} is taken by {holder}")
        assert persisted_manifest(stack) == manifest
        assert TAU_REF not in await installed_refs(api)


# -- the update ------------------------------------------------------------------------------------


async def test_an_update_bringing_a_taken_name_is_refused_and_the_installed_version_serves_on(
    stack: TaiStack, market_installer: MarketInstaller
) -> None:
    api = stack.api()
    await market_installer.install(stack, TAU_REF, None, version=TAU_VERSION_V1)
    await _wait_probe_serves(stack)
    async with _connector(api, _ADDED_NAME) as holder:
        manifest = persisted_manifest(stack)
        body = {"ref": TAU_REF, "version": TAU_VERSION_V2}

        refusal = await refusal_of(api, "POST", "/api/marketplace/update", json=body)

        assert refusal == (409, f"{_ADDED_NAME} is taken by {holder}")
        assert persisted_manifest(stack) == manifest
        assert (await installed_refs(api))[TAU_REF]["version"] == TAU_VERSION_V1
        assert await _sub_services(api) == set(TAU_SUB_SERVICES_V1)
        assert await _probe_serves(stack)


async def test_an_update_keeps_the_names_the_installed_version_holds(
    stack: TaiStack, market_installer: MarketInstaller
) -> None:
    api = stack.api()
    await market_installer.install(stack, TAU_REF, None, version=TAU_VERSION_V1)
    await _wait_probe_serves(stack)

    await api.post("/api/marketplace/update", json={"ref": TAU_REF, "version": TAU_VERSION_V2})

    assert (await installed_refs(api))[TAU_REF]["version"] == TAU_VERSION_V2
    assert await _sub_services(api) == {*TAU_SUB_SERVICES_V1, TAU_SUB_SERVICE_V2_ADDED}
    await _wait_probe_serves(stack)
