"""The tool-extensions router — GET/POST ``/api/tools/{name}/extensions`` over
the REAL manifest edit + reload path.

Each case drives the route handlers directly (the router-test pattern) inside a
live ``app.app_context``, with an in-memory config manager that round-trips the
manifest dict (``read_manifest`` + the ``mutate_manifest``/``replace_manifest``
seams) so ``reload_config`` actually re-reads the written manifest and rebinds the
branch tools — the same flow
``POST /api/mcp-config`` uses. Base tools ``shout``/``ping`` come from
``tests.app._fixtures.extended_tools``; the extension catalog (WRAPPER ``marka``/``markb``/
``argswrap`` + BACKEND ``backendx``/``backendy``) from ``tests.app._fixtures.ext_kinds``.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.manifest import ApiToolsConfig, normalize_extension_element

from tai42_skeleton.app import instance
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.operations import BadRequestError, OperationRegistry, operation_metadata_of
from tai42_skeleton.operations import tool_extensions as tool_extension_ops
from tai42_skeleton.routers import tool_extensions as router

from .._fakes.bus import FakeBus
from .._fakes.mcp_surface import clean_server, presets_and_tools_removed_after
from .._fakes.mounted_deployment import MountedDeployment, deployment
from .._fakes.ownership_check import every_role_reads_every_feature
from .._fakes.projected_tools import projected_operation_tools
from .._http_requests import json_request, raw_json_request
from .._http_responses import response_data, response_error
from .._writer_exit_edge import stand_in_edge
from ..connectors.custom._records import custom_record

pytestmark = [
    pytest.mark.usefixtures("door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
    pytest.mark.usefixtures(presets_and_tools_removed_after.__name__),
]

_EXT_MODULE = "tests.app._fixtures.ext_kinds"
_EXTENDED_TOOLS = "tests.app._fixtures.extended_tools"
_SPARE = "tests.routers._ext_fixtures"
_DUP = "tests.routers._ext_dup"


# -- request / response helpers ----------------------------------------------


async def _get(name: str) -> Any:
    return await router.get_tool_extensions(json_request("GET", f"/api/tools/{name}/extensions", name=name))


async def _post(name: str, combos: list[list[Any]]):
    return await router.set_tool_extensions(
        json_request("POST", f"/api/tools/{name}/extensions", name=name, body={"combos": combos})
    )


async def _post_combos(name: str, *, add: list[list[Any]] | None = None, remove: list[list[Any]] | None = None):
    return await router.modify_tool_extension_combos(
        json_request(
            "POST",
            f"/api/tools/{name}/extensions/combos",
            name=name,
            body={"add": add or [], "remove": remove or []},
        )
    )


async def _tools() -> set[str]:
    return set(await instance.app.tools.get_tools())


# -- manifest builders -------------------------------------------------------


def _single(extensions: dict[str, Any] | None = None, include: list[str] | None = None) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "title": "fx",
        "module": _EXTENDED_TOOLS,
        "include": ["shout", "ping"] if include is None else include,
    }
    if extensions is not None:
        cfg["extensions"] = extensions
    return {"extensions_modules": [_EXT_MODULE], "tools": [cfg]}


def _two(a_ext: dict[str, Any], b_ext: dict[str, Any]) -> dict[str, Any]:
    return {
        "extensions_modules": [_EXT_MODULE],
        "tools": [
            {"title": "fx", "module": _EXTENDED_TOOLS, "include": ["shout", "ping"], "extensions": a_ext},
            {"title": "fx2", "module": _SPARE, "include": ["spare"], "extensions": b_ext},
        ],
    }


def _dup() -> dict[str, Any]:
    return {
        "extensions_modules": [_EXT_MODULE],
        "tools": [
            {"title": "fx", "module": _EXTENDED_TOOLS, "include": ["shout"]},
            {"title": "dup", "module": _DUP, "include": ["shout"]},
        ],
    }


# -- fixtures ----------------------------------------------------------------


@pytest.fixture
def cfg(monkeypatch) -> dict[str, Any]:
    """An in-memory config manager: ``read_manifest`` returns the stored dict and the
    transactional seams replace it, so the route's edit + ``reload_config`` round
    trips exactly as against a file."""
    state: dict[str, Any] = {"manifest": {}}

    def read_manifest() -> dict[str, Any]:
        return deepcopy(state["manifest"])

    def _persist(manifest: dict[str, Any]) -> None:
        state["manifest"] = deepcopy(manifest)

    manager = instance.app.config.config_manager

    def mutate_manifest(mutator: Any) -> dict[str, Any]:
        # The transactional seam ConfigService drives: read the current document
        # (dynamically, so a test that re-patches ``read_manifest`` mid-flight is
        # honored), run the mutator, and persist only if it returns without raising.
        document = manager.read_manifest()
        mutator(document)
        _persist(document)
        return document

    def replace_manifest(document: dict[str, Any]) -> dict[str, Any]:
        _persist(document)
        return document

    monkeypatch.setattr(manager, "read_manifest", read_manifest)
    monkeypatch.setattr(manager, "read_manifest_preserved", read_manifest)
    monkeypatch.setattr(manager, "mutate_manifest", mutate_manifest)
    monkeypatch.setattr(manager, "replace_manifest", replace_manifest)
    monkeypatch.setattr(manager, "read_env", dict)
    # The store is the in-memory ``state`` of this one process: no other process shares it.
    monkeypatch.setattr(manager, "exclusive_write", nullcontext)
    return state


@asynccontextmanager
async def _running(cfg: dict[str, Any], manifest_dict: dict[str, Any]):
    """The app serving ``manifest_dict``, its route handlers called below the HTTP edge a request runs under."""
    cfg["manifest"] = deepcopy(manifest_dict)
    async with instance.app.app_context(Manifest.model_validate(manifest_dict)), stand_in_edge():
        yield


# -- GET ---------------------------------------------------------------------


def test_get_reports_map_combos_and_available(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            data = response_data(await _get("shout"))
            assert data["combos"] == [["marka"]]
            catalog = {entry["name"]: entry["kind"] for entry in data["available"]}
            assert catalog["marka"] == "wrapper"
            assert catalog["backendx"] == "backend"

    asyncio.run(run())


def test_get_unknown_tool_404(cfg):
    async def run():
        async with _running(cfg, _single()):
            resp = await _get("nope")
            assert resp.status_code == 404

    asyncio.run(run())


def test_get_multi_combo_is_lossless(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"], ["marka", "markb"]]})):
            assert response_data(await _get("shout"))["combos"] == [["marka"], ["marka", "markb"]]

    asyncio.run(run())


def test_get_unions_combos_across_configs(cfg):
    async def run():
        async with _running(cfg, _two({"shout": [["marka"]]}, {"shout": [["markb"]]})):
            # The manifest merges the two configs' combos; GET returns the union.
            assert response_data(await _get("shout"))["combos"] == [["marka"], ["markb"]]

    asyncio.run(run())


def test_get_empty_when_no_map_entry(cfg):
    async def run():
        async with _running(cfg, _single()):
            assert response_data(await _get("shout"))["combos"] == []

    asyncio.run(run())


# -- POST: apply + reload ----------------------------------------------------


def test_post_single_combo_binds_branch(cfg):
    async def run():
        async with _running(cfg, _single()):
            assert "shout_marka" not in await _tools()
            resp = await _post("shout", [["marka"]])
            assert resp.status_code == 200, response_error(resp)
            assert "shout_marka" in await _tools()
            assert await instance.app.tools.run_tool("shout_marka", {"text": "hi"}) == "hi|a"
            # The persisted config carries the new map; include is untouched.
            written = cfg["manifest"]["tools"][0]
            assert written["extensions"] == {"shout": [["marka"]]}
            assert written["include"] == ["shout", "ping"]

    asyncio.run(run())


def test_post_multi_combo_binds_all_and_round_trips(cfg):
    async def run():
        async with _running(cfg, _single()):
            resp = await _post("shout", [["marka"], ["markb"]])
            assert resp.status_code == 200, response_error(resp)
            assert {"shout_marka", "shout_markb"} <= await _tools()
            assert response_data(await _get("shout"))["combos"] == [["marka"], ["markb"]]

    asyncio.run(run())


def test_post_stacked_combo_binds_layered_branch(cfg):
    async def run():
        async with _running(cfg, _single()):
            resp = await _post("shout", [["marka", "markb"]])
            assert resp.status_code == 200, response_error(resp)
            tools = await _tools()
            assert {"shout_marka", "shout_marka_markb"} <= tools
            assert await instance.app.tools.run_tool("shout_marka_markb", {"text": "hi"}) == "hi|a|b"

    asyncio.run(run())


def test_post_edit_add_remove_reorder_survives_reload(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            # Add a combo.
            assert (await _post("shout", [["marka"], ["markb"]])).status_code == 200
            assert response_data(await _get("shout"))["combos"] == [["marka"], ["markb"]]
            # Remove a combo — the dropped branch tears down.
            assert (await _post("shout", [["markb"]])).status_code == 200
            tools = await _tools()
            assert "shout_markb" in tools
            assert "shout_marka" not in tools
            # Reorder.
            assert (await _post("shout", [["markb"], ["marka"]])).status_code == 200
            assert response_data(await _get("shout"))["combos"] == [["markb"], ["marka"]]

    asyncio.run(run())


def test_post_empty_combos_clears_and_drops_key(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            assert "shout_marka" in await _tools()
            resp = await _post("shout", [])
            assert resp.status_code == 200, response_error(resp)
            assert "shout_marka" not in await _tools()
            assert response_data(await _get("shout"))["combos"] == []
            # The clear drops the map key entirely (never a present-but-empty value).
            assert "extensions" not in cfg["manifest"]["tools"][0]

    asyncio.run(run())


# -- POST: guards (nothing written) ------------------------------------------


def test_post_double_backend_400_nothing_written(cfg):
    async def run():
        async with _running(cfg, _single()):
            before = deepcopy(cfg["manifest"])
            resp = await _post("shout", [["backendx", "backendy"]])
            assert resp.status_code == 400
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_empty_inner_combo_400_both_shapes(cfg):
    async def run():
        async with _running(cfg, _single()):
            before = deepcopy(cfg["manifest"])
            assert (await _post("shout", [[]])).status_code == 400
            assert (await _post("shout", [["marka"], []])).status_code == 400
            assert cfg["manifest"] == before

    asyncio.run(run())


_EMPTY_COMBO = (
    "invalid extensions for tool 'shout': extensions: Value error, extensions['shout']: "
    "an extension combo must not be empty; a combo names at least one extension"
)


def _mcp_tools() -> dict[str, Any]:
    registry = OperationRegistry()
    registry.register(operation_metadata_of(tool_extension_ops.set_tool_extensions))
    registry.register(operation_metadata_of(tool_extension_ops.modify_tool_extension_combos))
    return projected_operation_tools(registry, ApiToolsConfig(expose_destructive=True))


async def _direct_and_mcp_refusals(tool: str, **kwargs: Any) -> list[str]:
    with pytest.raises(BadRequestError) as direct:
        await getattr(tool_extension_ops, tool)(name="shout", **kwargs)
    with pytest.raises(ToolError) as mcp:
        await _mcp_tools()[tool](name="shout", **kwargs)
    return [str(direct.value), str(mcp.value)]


@pytest.mark.parametrize("combos", [[[]], [["marka"], []]])
def test_an_empty_combo_answers_one_text_on_the_http_mcp_and_direct_doors(cfg, combos):
    async def run():
        async with _running(cfg, _single()):
            before = deepcopy(cfg["manifest"])
            set_http = response_error(await _post("shout", combos))
            add_http = response_error(await _post_combos("shout", add=combos))
            set_others = await _direct_and_mcp_refusals("set_tool_extensions", combos=combos)
            add_others = await _direct_and_mcp_refusals("modify_tool_extension_combos", add=combos)
            assert [set_http, *set_others, add_http, *add_others] == [_EMPTY_COMBO] * 6
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_unknown_extension_400(cfg):
    async def run():
        async with _running(cfg, _single()):
            before = deepcopy(cfg["manifest"])
            resp = await _post("shout", [["ghost"]])
            assert resp.status_code == 400
            assert "unknown extension" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_consolidation_guard_409_nothing_written(cfg):
    async def run():
        async with _running(cfg, _two({"shout": [["marka"]]}, {"shout": [["markb"]]})):
            before = deepcopy(cfg["manifest"])
            resp = await _post("shout", [["argswrap"]])
            assert resp.status_code == 409
            assert "consolidate" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_two_configs_binding_one_tool_name_collide_at_boot(cfg):
    # Two tools configs each providing a tool named ``shout`` is a genuine name
    # collision. The tool surface refuses the SECOND bind
    # loudly at boot — aborting boot through the shared abort seam (a manifest-declared
    # module that cannot load), never a silent last-write-win.
    async def run():
        async with _running(cfg, _dup()):
            pass  # pragma: no cover — start() aborts before the body runs

    with pytest.raises(CorePluginBootError, match="is already registered"):
        asyncio.run(run())


def test_post_dynamic_unmaterialized_not_provided(cfg):
    async def run():
        async with _running(cfg, _single()):
            # A tool REQUESTED in the registry but never bound (absent from
            # resolved_includes) has no owning config to guess.
            instance.app._tool_registry.register_tool("phantom")
            resp = await _post("phantom", [["marka"]])
            assert resp.status_code == 400
            assert "not currently provided by any config" in response_error(resp)

    asyncio.run(run())


def test_post_on_preset_tool_not_provided(cfg):
    async def run():
        async with _running(cfg, _single()):
            # A preset tool is registered by the engine, provided by NO manifest
            # config — its extensions are authored via the presets API, so the
            # manifest route correctly refuses it.
            await instance.app.preset_manager.register("pre", "shout", {}, [], "d")
            assert "pre" in await _tools()
            resp = await _post("pre", [["marka"]])
            assert resp.status_code == 400
            assert "not currently provided by any config" in response_error(resp)

    asyncio.run(run())


def test_post_on_branch_tool_not_provided(cfg):
    async def run():
        # A branch/composed tool (the tool a combo PRODUCES, e.g. ``shout_marka``) is
        # never itself an extension TARGET — only its base ``shout`` is. Applying to
        # it must report "not currently provided" and persist nothing, never resolve a
        # bogus owner and write a branch-keyed mapping that then fails to rebind.
        async with _running(cfg, _single({"shout": [["marka"]]})):
            assert "shout_marka" in await _tools()  # a real, listable branch tool
            before = deepcopy(cfg["manifest"])
            resp = await _post("shout_marka", [["markb"]])
            assert resp.status_code == 400
            assert "not currently provided by any config" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


# -- dynamic (empty-include) config ------------------------------------------


def test_apply_on_dynamic_config_keeps_siblings_and_stays_dynamic(cfg):
    async def run():
        async with _running(cfg, _single(include=[])):
            resp = await _post("shout", [["marka"]])
            assert resp.status_code == 200, response_error(resp)
            tools = await _tools()
            # The mapped tool got its branch; the sibling survived the reload.
            assert {"shout", "shout_marka", "ping"} <= tools
            assert await instance.app.tools.run_tool("ping", {}) == "pong"
            # include stays empty — the allowlist never flipped, so the config is
            # still dynamic (a later-added tool would still appear).
            assert cfg["manifest"]["tools"][0]["include"] == []

    asyncio.run(run())


# -- POST: body-validation branches ------------------------------------------


def test_post_invalid_json_body_400(cfg):
    async def run():
        async with _running(cfg, _single()):
            resp = await router.set_tool_extensions(
                raw_json_request("POST", "/api/tools/shout/extensions", raw=b"not json", name="shout")
            )
            assert resp.status_code == 400
            assert response_error(resp) == "invalid JSON body"

    asyncio.run(run())


def test_post_non_object_body_400(cfg):
    async def run():
        async with _running(cfg, _single()):
            resp = await router.set_tool_extensions(
                json_request("POST", "/api/tools/shout/extensions", name="shout", body=[["marka"]])
            )
            assert resp.status_code == 400
            assert response_error(resp) == "body must be a JSON object"

    asyncio.run(run())


def test_post_missing_combos_400(cfg):
    async def run():
        async with _running(cfg, _single()):
            resp = await router.set_tool_extensions(
                json_request("POST", "/api/tools/shout/extensions", name="shout", body={})
            )
            assert resp.status_code == 400
            assert "combos" in response_error(resp)

    asyncio.run(run())


def test_post_combos_not_a_list_400(cfg):
    async def run():
        async with _running(cfg, _single()):
            resp = await router.set_tool_extensions(
                json_request("POST", "/api/tools/shout/extensions", name="shout", body={"combos": "nope"})
            )
            assert resp.status_code == 400
            assert "combos" in response_error(resp)

    asyncio.run(run())


# -- POST: fleet fan-out over the worker bus ---------------------------------


def _use_backend(monkeypatch, backend: object) -> None:
    monkeypatch.setattr(instance.app._backend_holder, "_backend", backend)


def test_post_apply_fans_out_over_the_worker_bus(cfg, monkeypatch):
    async def run():
        async with _running(cfg, _single()):
            # A multi-worker fleet: the reload broadcasts, and the response embeds the
            # per-origin report as its ``fanout`` summary. The fake bus stands in for
            # the request only, so the lifespan tears down the bus it joined.
            bus = FakeBus(origin="serve-x", remotes=["serve-w1"])
            with monkeypatch.context() as patch:
                patch.setattr(instance.app, "_bus", bus)
                resp = await _post("shout", [["marka"]])
            assert resp.status_code == 200, response_error(resp)
            data = response_data(resp)
            assert data["status"] == "ok"  # the local reload result rides the top level
            assert data["fanout"]["mode"] == "fleet"
            assert data["fanout"]["op"] == "reload_config"
            origins = {r["name"] for r in data["fanout"]["results"]}
            assert origins == {"serve-x", "serve-w1"}
            # The reload was broadcast to the whole fleet (targets None).
            assert bus.publish_calls[0][1] is None
            # The local apply still bound the branch tool.
            assert "shout_marka" in await _tools()

    asyncio.run(run())


def test_post_apply_local_only_without_backend(cfg, monkeypatch):
    async def run():
        _use_backend(monkeypatch, None)
        async with _running(cfg, _single()):
            resp = await _post("shout", [["marka"]])
            assert resp.status_code == 200, response_error(resp)
            data = response_data(resp)
            # A lone worker: the local reload result at the top level plus the
            # collapsed local-only fan-out note.
            assert data["status"] == "ok"
            assert data["fanout"]["mode"] == "local-only"
            assert "shout_marka" in await _tools()

    asyncio.run(run())


def test_post_providing_config_vanished_from_manifest_400(cfg, monkeypatch):
    async def run():
        async with _running(cfg, _single()):
            # The live manifest resolves an owner, but the persisted manifest read for
            # the write no longer carries that config (e.g. a concurrent edit) — the
            # apply refuses with a 400 rather than writing a config that is not there.
            monkeypatch.setattr(instance.app.config.config_manager, "read_manifest", lambda: {"tools": []})
            resp = await _post("shout", [["marka"]])
            assert resp.status_code == 400
            assert "not found in the manifest" in response_error(resp)

    asyncio.run(run())


def test_post_invalid_manifest_after_edit_400(cfg, monkeypatch):
    async def run():
        async with _running(cfg, _single()):
            # If the edited manifest fails validation it rejects loudly (400) BEFORE
            # persisting, so a malformed entry never corrupts the stored manifest.
            def boom(_: object) -> object:
                raise ValueError("bad manifest")

            monkeypatch.setattr(router.Manifest, "model_validate", boom)
            before = deepcopy(cfg["manifest"])
            resp = await _post("shout", [["marka"]])
            assert resp.status_code == 400
            assert "invalid extensions" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_rejected_while_reload_gate_held(cfg):
    async def run():
        # The apply is a gated route: a reload holding the gate rejects it 503.
        async with _running(cfg, _single()), reload_gate.driving():
            resp = await _post("shout", [["marka"]])
            assert resp.status_code == 503

    asyncio.run(run())


def test_post_on_mcp_provided_tool_applies(cfg, monkeypatch):
    from unittest.mock import AsyncMock

    fake_tool = type(
        "_FakeMcpTool",
        (),
        {
            "name": "ping",
            "description": "ping",
            "inputSchema": {"type": "object", "properties": {}},
            "outputSchema": {},
            "title": None,
            "annotations": None,
            "icons": None,
        },
    )()
    monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[fake_tool]))
    manifest = {
        "extensions_modules": [_EXT_MODULE],
        "mcp": [{"title": "probed", "include": [], "config": {"type": "http", "url": "http://x/mcp"}}],
    }

    async def run():
        async with _running(cfg, manifest):
            # An mcp config provides the tool (normalized ``probed__ping``); the write
            # targets that config's extensions map (the mcp owner-resolution path).
            resp = await _post("probed__ping", [["marka"]])
            assert resp.status_code == 200, response_error(resp)
            assert cfg["manifest"]["mcp"][0]["extensions"] == {"probed__ping": [["marka"]]}
            assert "probed__ping_marka" in await _tools()

    asyncio.run(run())


def test_post_apply_local_reload_failure_after_manifest_write_propagates(cfg, monkeypatch):
    async def run():
        async with _running(cfg, _single()):
            # The manifest write lands through the transaction; the LOCAL reload then
            # fails. Per the pipeline's failure discipline the reload is still
            # broadcast (siblings converge on the persisted state) and the call
            # re-raises with the fleet report attached.
            async def _boom() -> dict[str, Any]:
                raise RuntimeError("local reload boom")

            monkeypatch.setattr(instance.app, "_reload_config", _boom)
            # The failed reload leaves this worker's state unknown, so the change owes its own
            # restart, which the edge runs on a fake bus rather than on this process. The fake bus
            # stands in for the request only, so the lifespan tears down the bus it joined.
            with monkeypatch.context() as patch:
                patch.setattr(instance.app, "_bus", FakeBus(origin="serve-x"))
                with pytest.raises(RuntimeError, match="local reload boom"):
                    await _post("shout", [["marka"]])
            # The write already landed before the reload/broadcast — the new combos
            # are persisted, so re-running the apply is the recovery.
            assert cfg["manifest"]["tools"][0]["extensions"] == {"shout": [["marka"]]}

    asyncio.run(run())


# -- POST combos: granular add / remove --------------------------------------


def test_post_combos_add_appends_and_binds(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            resp = await _post_combos("shout", add=[["markb"]])
            assert resp.status_code == 200, response_error(resp)
            assert response_data(resp)["combos"] == [["marka"], ["markb"]]
            assert {"shout_marka", "shout_markb"} <= await _tools()
            assert cfg["manifest"]["tools"][0]["extensions"] == {"shout": [["marka"], ["markb"]]}

    asyncio.run(run())


def test_post_combos_remove_drops_and_tears_down(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"], ["markb"]]})):
            resp = await _post_combos("shout", remove=[["markb"]])
            assert resp.status_code == 200, response_error(resp)
            assert response_data(resp)["combos"] == [["marka"]]
            tools = await _tools()
            assert "shout_marka" in tools
            assert "shout_markb" not in tools

    asyncio.run(run())


def test_post_combos_add_and_remove_in_one_call(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            resp = await _post_combos("shout", add=[["markb"]], remove=[["marka"]])
            assert resp.status_code == 200, response_error(resp)
            # New list = current minus removed, additions appended in order.
            assert response_data(resp)["combos"] == [["markb"]]

    asyncio.run(run())


def test_post_combos_both_empty_400(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            before = deepcopy(cfg["manifest"])
            resp = await _post_combos("shout")
            assert resp.status_code == 400
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_combos_duplicate_add_400_nothing_written(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            before = deepcopy(cfg["manifest"])
            resp = await _post_combos("shout", add=[["marka"]])
            assert resp.status_code == 400
            assert "already attached" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_combos_absent_remove_404_nothing_written(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            before = deepcopy(cfg["manifest"])
            resp = await _post_combos("shout", remove=[["markb"]])
            assert resp.status_code == 404
            assert "not attached" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_combos_unregistered_tool_404(cfg):
    async def run():
        async with _running(cfg, _single()):
            resp = await _post_combos("nope", add=[["marka"]])
            assert resp.status_code == 404
            assert "not a registered tool" in response_error(resp)

    asyncio.run(run())


def test_post_combos_registered_but_unowned_tool_400(cfg):
    async def run():
        async with _running(cfg, _single()):
            # A preset tool is registered (passes the registration check) but is
            # provided by NO manifest config — owner resolution refuses it.
            await instance.app.preset_manager.register("pre", "shout", {}, [], "d")
            assert "pre" in await _tools()
            resp = await _post_combos("pre", add=[["marka"]])
            assert resp.status_code == 400
            assert "not currently provided by any config" in response_error(resp)

    asyncio.run(run())


def test_post_combos_add_unknown_extension_400_nothing_written(cfg):
    async def run():
        async with _running(cfg, _single({"shout": [["marka"]]})):
            before = deepcopy(cfg["manifest"])
            resp = await _post_combos("shout", add=[["ghost"]])
            assert resp.status_code == 400
            assert "unknown extension" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_combos_consolidation_guard_409_nothing_written(cfg):
    async def run():
        async with _running(cfg, _two({"shout": [["marka"]]}, {"shout": [["markb"]]})):
            before = deepcopy(cfg["manifest"])
            resp = await _post_combos("shout", add=[["argswrap"]])
            assert resp.status_code == 409
            assert "consolidate" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_combos_providing_config_vanished_from_manifest_400(cfg, monkeypatch):
    async def run():
        async with _running(cfg, _single()):
            # The live manifest resolves an owner, but the persisted manifest read for
            # the write no longer carries that config — the merge write refuses (400)
            # rather than writing a config that is gone.
            monkeypatch.setattr(instance.app.config.config_manager, "read_manifest", lambda: {"tools": []})
            resp = await _post_combos("shout", add=[["marka"]])
            assert resp.status_code == 400
            assert "not found in the manifest" in response_error(resp)

    asyncio.run(run())


def test_post_combos_invalid_manifest_after_edit_400(cfg, monkeypatch):
    async def run():
        async with _running(cfg, _single()):

            def boom(_: object) -> object:
                raise ValueError("bad manifest")

            monkeypatch.setattr(router.Manifest, "model_validate", boom)
            before = deepcopy(cfg["manifest"])
            resp = await _post_combos("shout", add=[["marka"]])
            assert resp.status_code == 400
            assert "invalid extensions" in response_error(resp)
            assert cfg["manifest"] == before

    asyncio.run(run())


def test_post_combos_dict_element_membership_matches_stored_form(cfg):
    async def run():
        combo = [{"name": "marka", "config": {"schema": {"type": "object"}}}]
        async with _running(cfg, _single({"shout": [combo]})):
            # Removing the config-bearing combo matches by the stored (contract)
            # form, and re-removing it 404s.
            resp = await _post_combos("shout", remove=[combo])
            assert resp.status_code == 200, response_error(resp)
            assert response_data(resp)["combos"] == []
            assert (await _post_combos("shout", remove=[combo])).status_code == 404

    asyncio.run(run())


# -- dict-element (ExtensionElement) door widening ---------------------------


def test_post_dict_element_round_trips(cfg):
    async def run():
        async with _running(cfg, _single()):
            # A config-bearing dict element (the ExtensionElement shape) authors,
            # binds, and round-trips losslessly through the GET union view.
            combo = [{"name": "marka", "config": {"schema": {"type": "object"}}}]
            resp = await router.set_tool_extensions(
                json_request("POST", "/api/tools/shout/extensions", name="shout", body={"combos": [combo]})
            )
            assert resp.status_code == 200, response_error(resp)
            assert "shout_marka" in await _tools()
            assert response_data(await _get("shout"))["combos"] == [combo]

    asyncio.run(run())


def test_post_mixed_string_and_dict_elements_round_trip(cfg):
    async def run():
        async with _running(cfg, _single()):
            combo = ["marka", {"name": "markb", "config": {"k": 1}}]
            resp = await router.set_tool_extensions(
                json_request("POST", "/api/tools/shout/extensions", name="shout", body={"combos": [combo]})
            )
            assert resp.status_code == 200, response_error(resp)
            assert response_data(await _get("shout"))["combos"] == [combo]

    asyncio.run(run())


@pytest.mark.parametrize(
    "element",
    [
        {"config": {"k": 1}},  # missing name
        {"name": "marka"},  # missing config
        {"name": "marka", "config": "nope"},  # non-dict config
        {"name": "marka", "config": {}, "extra": 1},  # extra keys
    ],
)
def test_post_rejects_malformed_dict_element(cfg, element):
    async def run():
        async with _running(cfg, _single()):
            resp = await router.set_tool_extensions(
                json_request("POST", "/api/tools/shout/extensions", name="shout", body={"combos": [[element]]})
            )
            assert resp.status_code == 400

    asyncio.run(run())


def test_post_rejects_unregistered_dict_element_name(cfg):
    async def run():
        async with _running(cfg, _single()):
            # Structurally valid (carries a config to get PAST the parser), but the
            # name is not a registered extension — the registry check rejects it.
            resp = await router.set_tool_extensions(
                json_request(
                    "POST",
                    "/api/tools/shout/extensions",
                    name="shout",
                    body={"combos": [[{"name": "not_registered", "config": {}}]]},
                )
            )
            assert resp.status_code == 400
            assert "not_registered" in response_error(resp)

    asyncio.run(run())


@pytest.mark.parametrize("element", ["", 5, {"config": {}}, {"name": "x"}, {"name": "x", "config": {}, "bogus": 1}])
def test_combo_element_refuses_with_the_contract_normalizer_message(cfg, element: object) -> None:
    with pytest.raises(ValueError, match="extension") as contract:
        normalize_extension_element(element)

    async def run():
        async with _running(cfg, _single()):
            resp = await _post("shout", [[element]])
            assert resp.status_code == 400
            assert response_error(resp) == (
                f"invalid extensions for tool 'shout': extensions: Value error, extensions['shout']: {contract.value}"
            )

    asyncio.run(run())


# -- a custom connector's tool ----------------------------------------------------


@pytest.mark.usefixtures(deployment.__name__)
async def test_a_write_by_one_a_custom_connector_is_shared_with_answers_404(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)
    by_url = {"type": "mcp-url", "definition": {"url": "https://relay.example/mcp"}, "credential": {"kind": "none"}}
    deployment.hold_custom(custom_record(**by_url, visibility="shared", shared_with=["bob"]))
    bob = CallerIdentity(user_id="bob", principal="bob", is_admin=False, principal_is_admin=False, key_fingerprint="")

    async with deployment.serving(), stand_in_edge():
        with execution_identity_scope(bob):
            assert (await _get("relay__send")).status_code == 200
            for refused in (
                await _post("relay__send", [["plainwrap"]]),
                await _post_combos("relay__send", add=[["plainwrap"]]),
            ):
                assert refused.status_code == 404
                assert response_error(refused) == "connector relay_0a1b2c3d is not yours or does not exist"

    assert deployment.writes == []
