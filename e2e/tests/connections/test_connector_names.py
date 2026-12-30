"""Tools' and connectors' names as one list, and a connector's tools at each door, on two replicas.

Each door that writes a chosen name is asked for one another holder has, and names that holder: a connector's create
and rename, every write of a preset, and an entry a manifest write adds. A rename moves what is made over the
connector's tools, a preset whose name a tool binds waits for its owner's rename, and a connector out of a caller's
reach has no tool at any door that lists, reads, writes over or calls one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.connections import UNSERVED_MCP_URL, connector_body, connector_directory
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.managed_mcp import ManagedHttpMcpServer
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach
from tai42_e2e.tool_calls import BIND_DEADLINE, call_as, refusal_text
from tai42_e2e.tool_runs import run_refused
from tai42_e2e.waiting import wait_for_async

from ._connector_reach_support import (
    PONG,
    answered,
    as_key,
    connected_connector,
    listed_tools,
    make_connector,
    make_preset,
    refused,
    replicas,
    share,
    tools_settled,
    unknown,
)

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "kind:versioning",
    "mutable",
    "probe-tools",
    "process",
    "setting:managed-mcp-server",
    "topology:replicas",
)

_EXTENSION = "prometheus_metrics"
_PLATFORM_TOOL = "delete_preset"
_MODULE_TOOL = "generate_uuid"
_MODULE = "tai42_toolbox.tools.generate_uuid"
# The most characters a served tool name has.
_SERVED_MAX = 64


# -- fixtures --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stack(ownership_stack: TaiStack) -> TaiStack:
    return ownership_stack


# -- helpers ---------------------------------------------------------------------------------------


def _taken(name: str, holder: str) -> tuple[int, str]:
    return 409, f"{name} is taken by {holder}"


async def _echo_preset(api: ApiClient, name: str, **fields: Any) -> str:
    return await make_preset(api, name, "e2e_echo", {"payload": name}, **fields)


async def _add_entry(admin: ApiClient, title: str, url: str) -> None:
    await admin.post("/api/mcp-config/entries", json={"entries": [_entry(title, url)]})


def _entry(title: str, url: str) -> dict[str, Any]:
    return {"title": title, "config": {"url": url}}


async def _label(api: ApiClient, tool: str, display_name: str) -> None:
    await api.request("PATCH", f"/api/tool-meta/tools/{tool}", json={"display_name": display_name})


async def _overlay(api: ApiClient) -> dict[str, str | None]:
    """The display name each tool's overlay row in the caller's reach gives it."""
    return {row["tool_name"]: row["display_name"] for row in (await api.get("/api/tool-meta"))["meta"]}


# -- a connector's name ----------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Upper", "9first", "with-dash", "a" * 33])
async def test_a_connector_name_of_another_shape_is_refused(stack: TaiStack, name: str) -> None:
    refusal = await refusal_of(stack.api(), "POST", "/api/connectors", json=connector_body(name, UNSERVED_MCP_URL))
    assert refusal == (400, f"connector name {name} must match ^[a-z][a-z0-9_]{{0,31}}$")


@pytest.mark.parametrize("name", ["two__parts", "open_"])
async def test_a_connector_name_that_would_split_a_served_name_elsewhere_is_refused(stack: TaiStack, name: str) -> None:
    refusal = await refusal_of(stack.api(), "POST", "/api/connectors", json=connector_body(name, UNSERVED_MCP_URL))
    assert refusal == (400, f"connector name {name} must not hold __ or end in _")


async def test_a_connectors_create_and_rename_are_refused_a_name_any_holder_has(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, other = person_key(stack, uniq), person_key(stack, uniq)
    theirs = await make_connector(as_key(stack, other), uniq("theirs"), served.url)
    preset = await _echo_preset(as_key(stack, other), uniq("pre"), extensions=[[_EXTENSION]])
    mine = await make_connector(as_key(stack, maker), uniq("mine"), served.url)
    directory = (await connector_directory(as_key(stack, maker))).values()
    installed = next(view["name"] for view in directory if view["source"]["kind"] == "marketplace")
    holders = {
        # Another person's private connector and preset are named too: the list is the deployment's.
        theirs.name: f"connector {theirs.name}",
        installed: f"connector {installed}",
        preset: f"preset {preset}",
        f"{preset}_{_EXTENSION}": f"preset {preset}",
        "mounted": "the manifest entry mounted",
        _PLATFORM_TOOL: "the platform",
    }

    for port in replicas(stack):
        api = as_key(stack, maker, port)
        for name, holder in holders.items():
            created = await refusal_of(api, "POST", "/api/connectors", json=connector_body(name, served.url))
            assert created == _taken(name, holder)
            assert await refusal_of(api, "PUT", mine.path, json={"name": name}) == _taken(name, holder)
    assert (await as_key(stack, maker).get(mine.path))["name"] == mine.name


# -- a preset's name -------------------------------------------------------------------------------


async def test_a_preset_is_refused_a_name_or_a_branch_a_connector_has_at_every_write(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker = person_key(stack, uniq)
    api = as_key(stack, maker)
    name, fresh = uniq("pre"), uniq("new")
    await _echo_preset(api, name, extensions=[[_EXTENSION]])
    first = (await api.get(f"/api/presets/{name}"))["active_version"]
    await api.post(f"/api/presets/{name}/versions", json={"extensions": []})
    # The branch's name is free once the active body composes it no more.
    branch = await make_connector(api, f"{name}_{_EXTENSION}", served.url)
    fresh_branch = await make_connector(api, f"{fresh}_{_EXTENSION}", served.url)
    refusal = _taken(branch.name, f"connector {branch.name}")
    fresh_refusal = _taken(fresh_branch.name, f"connector {fresh_branch.name}")

    for port in replicas(stack):
        on = as_key(stack, maker, port)
        create = {"base_tool": "e2e_echo", "description": "a saved call", "fixed_kwargs": {}}
        named = {**create, "name": branch.name}
        branched = {**create, "name": fresh, "extensions": [[_EXTENSION]]}
        assert await refusal_of(on, "POST", "/api/presets", json=named) == refusal
        assert await refusal_of(on, "POST", "/api/presets", json=branched) == fresh_refusal
        path = f"/api/presets/{name}"
        assert await refusal_of(on, "POST", f"{path}/versions", json={"extensions": [[_EXTENSION]]}) == refusal
        assert await refusal_of(on, "POST", f"{path}/rollback", json={"version": first}) == refusal
        assert await refusal_of(on, "POST", f"{path}/rename", json={"new_name": branch.name}) == refusal
    assert (await api.get(f"/api/presets/{name}"))["extensions"] == []


# -- a manifest entry's title ----------------------------------------------------------------------


async def test_a_title_a_manifest_write_adds_is_asked_as_it_is_served(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    admin = stack.api()
    connector = await make_connector(as_key(stack, person_key(stack, uniq)), uniq("own"), served.url)
    preset = await _echo_preset(admin, uniq("saved"))
    before = await admin.get("/api/manifest/preserved")
    twice = uniq("twice")

    async def refusal(*titles: str) -> tuple[int, str]:
        entries = [_entry(title, served.url) for title in titles]
        return await refusal_of(admin, "POST", "/api/mcp-config/entries", json={"entries": entries})

    dashed = connector.name.replace("_", "-").upper()
    assert await refusal(dashed) == _taken(connector.name, f"connector {connector.name}")
    assert await refusal(preset) == _taken(preset, f"preset {preset}")
    first = twice.replace("_", "-")
    assert await refusal(first, twice) == _taken(twice, f"the manifest entry {first}")
    status, text = await refusal("two__parts")
    assert (status, "manifest entry name two__parts must not hold __ or end in _" in text) == (400, True), text
    status, text = await refusal("two--parts")
    assert status == 400
    assert (
        "manifest entry two--parts is served as two__parts: "
        "manifest entry name two__parts must not hold __ or end in _" in text
    ), text
    assert await admin.get("/api/manifest/preserved") == before


# Two manifest writes, each rebuilding both replicas.
@pytest.mark.timeout(300)
async def test_a_servers_tools_are_served_under_its_title_and_one_of_too_long_a_name_is_skipped(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    await served.wait_serving()
    admin = stack.api()
    title = f"{uniq('Long').replace('_', '-')}-".ljust(_SERVED_MAX - len("__ping"), "x")
    prefix = title.lower().replace("-", "_")
    too_long = f"{prefix}__media"
    await _add_entry(admin, title, served.url)
    try:
        for port in replicas(stack):
            on = stack.api(port)

            async def bound(on: ApiClient = on) -> bool:
                return title in (await on.get("/api/mcp-status"))["bound"]

            await wait_for_async(bound, deadline=BIND_DEADLINE, message=f"port {port} never bound {title}")
            status = await on.get("/api/mcp-status")
            assert set(status["bound"][title]) == {f"{prefix}__ping", f"{prefix}__echo"}
            skipped = {row["name"]: row["reason"] for row in status["skipped"][title]}
            assert skipped[too_long] == f"{too_long} is longer than {_SERVED_MAX} characters"
            advertised = await on.get(f"/api/mcp-status/{title}/advertised-tools")
            reasons = {row["name"]: row["unbound_reason"] for row in advertised["tools"]}
            assert (reasons[f"{prefix}__ping"], reasons[too_long]) == (None, "name_too_long")
            async with stack.mcp(port=port, auth=stack.auth_token) as mcp:
                assert (await mcp.call_tool(f"{prefix}__ping", {})).data == PONG
    finally:
        await admin.delete(f"/api/mcp-config/entries/{title}")


# -- a rename --------------------------------------------------------------------------------------


# An extension set and two renames, each re-mounted on both replicas.
@pytest.mark.timeout(300)
async def test_a_renamed_connector_serves_and_keeps_what_is_made_over_its_tools_under_the_new_names(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker = person_key(stack, uniq)
    api = as_key(stack, maker)
    connector = await connected_connector(stack, maker, uniq("old"), served)
    branch = f"{connector.ping}_{_EXTENSION}"
    await api.post(f"/api/tools/{connector.ping}/extensions", json={"combos": [[_EXTENSION]]})
    await tools_settled(stack, maker, present={branch})
    for tool, label in ((connector.ping, "Probe"), (branch, "Counted probe")):
        await _label(api, tool, label)
    new = uniq("new")

    answer = await as_key(stack, maker, stack.port_b).put(connector.path, json={"name": new})

    assert (answer["connector"]["id"], answer["connector"]["name"]) == (connector.id, new)
    assert answer["revoked_connections"] == 0
    renamed, renamed_branch = f"{new}__ping", f"{new}__ping_{_EXTENSION}"
    await tools_settled(stack, maker, present={renamed, renamed_branch}, absent={connector.ping, branch})
    for port in replicas(stack):
        overlay = await _overlay(as_key(stack, maker, port))
        assert (overlay[renamed], overlay[renamed_branch]) == ("Probe", "Counted probe")
        assert not {connector.ping, branch} & overlay.keys()
        assert await answered(stack, maker, renamed, port=port) == PONG
        assert unknown(connector.ping) in await refused(stack, maker, connector.ping, port=port)
    # The name it left is free.
    await make_connector(as_key(stack, person_key(stack, uniq)), connector.name, served.url)


async def test_a_held_tool_keeps_its_connectors_name_and_its_place_in_the_pick(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    api = as_key(stack, maker)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    await share(api, connector.path, sharee)
    own = await make_preset(api, uniq("saved"), connector.ping, {})
    theirs = await make_preset(as_key(stack, sharee), uniq("theirs"), connector.ping, {})
    line = f"- preset {own!r} has base tool {connector.ping!r}"
    withheld = "- preset: 1 you may not read"

    for port in replicas(stack):
        on = as_key(stack, maker, port)
        for body, head, clears in (
            (
                {"name": uniq("new")},
                f"connector {connector.name} cannot be renamed",
                "remove those references first",
            ),
            (
                {"exclude_tools": ["ping"]},
                f"Server {connector.name}: {connector.ping} is used",
                "remove those references first, or keep those tools offered",
            ),
        ):
            status, text = await refusal_of(on, "PUT", connector.path, json=body)
            opening, *lines, tail = text.splitlines()
            assert (status, opening) == (409, f"{head} — held by:")
            # A holder out of the maker's reach refuses too, counted and not named.
            assert sorted(lines) == sorted([line, withheld])
            assert tail == f"{clears}; the others need their owners"
            assert theirs not in text

    # A tool nothing holds leaves the pick, and the pick is the maker's to read.
    await api.put(connector.path, json={"exclude_tools": ["echo"]})
    await tools_settled(stack, sharee, present={connector.ping}, absent={connector.tool("echo")})


# -- a preset whose name a tool binds --------------------------------------------------------------


# Two manifest writes, each rebuilding both replicas.
@pytest.mark.timeout(300)
async def test_a_preset_whose_name_a_modules_tool_binds_waits_for_its_owners_rename(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, admin = person_key(stack, uniq), stack.api()
    await _echo_preset(as_key(stack, owner), _MODULE_TOOL)
    title, freed = uniq("module"), uniq("freed")
    entry = {"title": title, "module": _MODULE, "include": [_MODULE_TOOL]}
    await admin.post("/api/tools-config/entries", json={"entries": [entry]})
    try:
        reason = f"its name '{_MODULE_TOOL}' is taken"
        for port in replicas(stack):
            on = as_key(stack, owner, port)

            async def displaced(on: ApiClient = on) -> bool:
                return (await on.get(f"/api/presets/{_MODULE_TOOL}"))["displaced_from"] == _MODULE_TOOL

            await wait_for_async(displaced, deadline=BIND_DEADLINE, message=f"port {port} never displaced the preset")
            view = await on.get(f"/api/presets/{_MODULE_TOOL}")
            assert (view["conflicted"], view["conflicted_reason"]) == (True, reason)
            conflicted = (409, f"preset '{_MODULE_TOOL}' is conflicted: {reason}")
            path = f"/api/presets/{_MODULE_TOOL}"
            assert await refusal_of(on, "POST", f"{path}/versions", json={"description": "another"}) == conflicted
            assert await refusal_of(on, "POST", f"{path}/rollback", json={"version": 1}) == conflicted
            # The name calls the module's tool, never the preset.
            assert await answered(stack, owner, _MODULE_TOOL, port=port) != _MODULE_TOOL

        await as_key(stack, owner).post(f"/api/presets/{_MODULE_TOOL}/rename", json={"new_name": freed})

        await tools_settled(stack, owner, present={freed, _MODULE_TOOL})
        for port in replicas(stack):
            view = await as_key(stack, owner, port).get(f"/api/presets/{freed}")
            assert (view["conflicted"], view["displaced_from"]) == (False, None)
            assert await answered(stack, owner, freed, port=port) == _MODULE_TOOL
    finally:
        await admin.delete(f"/api/tools-config/entries/{title}")


# -- the view at both doors ------------------------------------------------------------------------


async def test_a_connector_out_of_reach_has_no_tool_at_any_door(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, other = person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    tool, title = connector.ping, connector.id
    await _label(as_key(stack, maker), tool, "Probe")

    for port in replicas(stack):
        holds = as_key(stack, maker, port)
        assert tool in await listed_tools(stack, maker, port)
        assert tool in await holds.get("/api/tools")
        assert (await _overlay(holds))[tool] == "Probe"
        status = await holds.get("/api/mcp-status")
        assert tool in status["bound"][title]
        assert status["custom_connectors"][title]["display_name"] == f"Server {connector.name}"
        advertised = await holds.get(f"/api/mcp-status/{title}/advertised-tools")
        assert advertised["display_name"] == f"Server {connector.name}"

        # An administrator is out of a private connector's reach as anyone else is.
        for token, outside in (
            (other.token, as_key(stack, other, port)),
            (stack.auth_token, stack.api(port)),
        ):
            async with stack.mcp(port=port, auth=token) as mcp:
                assert tool not in await mcp.tool_names()
                result = await mcp.call_tool(tool, {}, raise_on_error=False)
            assert unknown(tool) in refusal_text(result)
            assert tool not in await outside.get("/api/tools")
            assert tool not in await _overlay(outside)
            status = await outside.get("/api/mcp-status")
            assert title not in {*status["bound"], *status["health"], *status["custom_connectors"]}
            for method, path, body, text in (
                ("GET", f"/api/tools/{tool}/schema", None, f"Tool {tool!r} not registered"),
                ("GET", f"/api/tools/{tool}/extensions", None, f"tool {tool!r} is not a registered tool"),
                ("PATCH", f"/api/tool-meta/tools/{tool}", {"display_name": "Mine"}, unknown(tool)),
                ("POST", "/api/tool-runs", {"tool_name": tool, "arguments": {}}, unknown(tool)),
                ("GET", f"/api/mcp-status/{title}/advertised-tools", None, f"unknown mcp title {title!r}"),
            ):
                assert await refusal_of(outside, method, path, json=body) == (404, text), (port, path)
        assert await run_refused(stack.api(port), tool) == (404, unknown(tool))
    assert (await _overlay(as_key(stack, maker)))[tool] == "Probe"


async def test_a_sharee_reads_and_calls_a_connectors_tools_and_writes_none_of_its_settings(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    await share(as_key(stack, maker), connector.path, sharee)

    for port in replicas(stack):
        api = as_key(stack, sharee, port)
        assert connector.ping in await listed_tools(stack, sharee, port)
        assert connector.id in (await api.get("/api/mcp-status"))["bound"]
        # The sharee's call passes the gate and asks for a connection of their own.
        assert unknown(connector.ping) not in str(
            (await call_as(stack, sharee.token, connector.ping, port=port)).content
        )
        written = await refusal_of(
            api, "POST", f"/api/tools/{connector.ping}/extensions", json={"combos": [[_EXTENSION]]}
        )
        assert written == (404, out_of_reach("connector", connector.id))
