"""Op-level oracles for the runtime fleet ops: ``update_manifest``, ``reload_mcp``,
``reload_failed_mcps`` and ``deregister_mcp``.

``update_manifest`` persists the whole posted document through the replace pipeline
(``!ENV`` markers intact) and reloads the fleet; a backend-needs-bus fault maps to a
loud 400 before any persist. The reload/deregister ops
apply on this worker when targeted, then broadcast; a local-apply raise aborts before any
broadcast, and an unknown title is a loud 404. ``update_manifest`` is tier-2, off the
default surface.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.manifest import ApiToolsConfig
from tai42_kit.settings import reset_all_settings
from tests._fakes.served_routes import routes_serving_every_operation_of

from tai42_skeleton.app.bus.models import LocalApplyResult, OpOutcome
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError
from tai42_skeleton.operations.manifest import runtime as runtime_ops
from tai42_skeleton.operations.manifest import sections as section_ops
from tai42_skeleton.operations.projection import is_tier2, project_operations
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.operations.response_models.manifest import McpAdvertisedTools

from ..._fakes.bus import FakeBus
from ..._worker_bus import disable_bus
from ...config.fake_pipeline import discarded_build_failure
from .conftest import (
    _Admin,
    _install,
    _install_pipeline,
    _mount,
    _mounted,
    _mounted_custom,
    _own_custom_connectors,
    _ReloadAdmin,
    _ReplaceStore,
)

# -- update_manifest (persist-through via the ConfigService pipeline) ----------


async def test_update_manifest_persists_through_and_reloads(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _ReplaceStore()
    admin = _ReloadAdmin({"status": "ok", "env_keys": 2, "awaiting_respawn": []})
    bus = _install_pipeline(monkeypatch, store=store, admin=admin)

    result = await runtime_ops.update_manifest("mcp: []\n")

    # The whole posted document is validated, persisted, reloaded locally, and the
    # reload broadcast to the WHOLE fleet (targets None); a lone worker collapses the
    # fan-out to the local note.
    assert store.replaced == [{"mcp": []}]
    assert admin.calls == 1
    assert bus.publish_calls[0][0] == {"op": "reload_config"}
    assert bus.publish_calls[0][1] is None
    assert result == {
        "status": "ok",
        "env_keys": 2,
        "fanout": {"mode": "local-only", "note": "no worker bus configured; only this worker reloaded"},
        "recycle": None,
        "awaiting_respawn": [],
        "roll_deferred": False,
        "roll_deferred_to": None,
        "span_release_error": None,
    }


async def test_a_manifest_the_server_cannot_start_with_is_a_bad_request_with_nothing_persisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = await discarded_build_failure(CorePluginBootError("tools plugin 'pkg.absent' failed to import"))
    store = _ReplaceStore()
    bus = _install_pipeline(monkeypatch, store=store, admin=_ReloadAdmin(raises=failure))

    with pytest.raises(
        BadRequestError,
        match=r"^invalid manifest: the server cannot start with this config: "
        r"tools plugin 'pkg\.absent' failed to import$",
    ):
        await runtime_ops.update_manifest("mcp: []\n")

    assert store.replaced == []
    assert bus.publish_calls == []


async def test_update_manifest_persists_env_markers_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    # A marker-carrying document pushed through the replace surface persists with its
    # ``!ENV`` markers INTACT — the resolved value is used only for in-memory
    # validation, so no secret ever bakes to disk.
    monkeypatch.setenv("TAI_BUS_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HOOKS_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("TAI_BACKEND", "myapp.backend")
    reset_all_settings()
    try:
        store = _ReplaceStore()
        _install_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

        await runtime_ops.update_manifest("backend_module: !ENV ${TAI_BACKEND}\n")

        # The marker string survives verbatim — never the resolved ``myapp.backend``.
        assert store.replaced == [{"backend_module": "!ENV ${TAI_BACKEND}"}]
    finally:
        reset_all_settings()


async def test_update_manifest_backend_without_bus_maps_to_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # A replacement that registers a task backend with no worker bus configured is
    # refused by ConfigService's backend-needs-bus invariant, which raises the
    # RuntimeError ``BackendNeedsBusError`` at MUTATE time. The op must map it to a loud
    # 400 naming TAI_BUS_REDIS_URL, not let it escape as an unhandled 500.
    disable_bus(monkeypatch)
    try:
        store = _ReplaceStore()
        _install_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

        with pytest.raises(BadRequestError, match="TAI_BUS_REDIS_URL"):
            await runtime_ops.update_manifest("backend_module: myapp.backend\n")

        assert store.replaced == []  # rejected in validation, before any persist
    finally:
        reset_all_settings()


async def test_update_manifest_backend_without_hooks_store_maps_to_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # A replacement that registers a task backend over an in-memory hooks registry is
    # refused by ConfigService's backend-needs-hooks-store invariant at mutate time; the
    # op maps it to a loud 400 naming HOOKS_REDIS_URL.
    monkeypatch.setenv("TAI_BUS_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.delenv("HOOKS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    reset_all_settings()
    try:
        store = _ReplaceStore()
        _install_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

        with pytest.raises(BadRequestError, match="HOOKS_REDIS_URL"):
            await runtime_ops.update_manifest("backend_module: myapp.backend\n")

        assert store.replaced == []  # rejected in validation, before any persist
    finally:
        reset_all_settings()


# -- reload_mcp ---------


async def test_reload_mcp_untargeted_applies_locally_and_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(
        live_manifest={"mcp": [{"title": "svc"}]},
        results={"reload_mcp": {"title": "svc", "status": "ok", "tools": ["t1"]}},
    )
    bus = _install(monkeypatch, admin=admin)

    result = await runtime_ops.reload_mcp("svc")

    assert admin.calls == [("reload_mcp", "svc")]
    assert bus.publish_calls == [
        (
            {"op": "reload_mcp", "title": "svc"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload={"title": "svc", "status": "ok", "tools": ["t1"]}),
        )
    ]
    assert result["results"][0]["payload"] == {"title": "svc", "status": "ok", "tools": ["t1"]}


async def test_reload_mcp_targeted_to_remote_skips_local(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(
        live_manifest={"mcp": [{"title": "svc"}]},
        results={"reload_mcp": {"title": "svc", "status": "ok"}},
    )
    bus = _install(monkeypatch, admin=admin, bus=FakeBus(remotes=["serve-w1"]))

    result = await runtime_ops.reload_mcp("svc", ["serve-w1"])

    assert admin.calls == []  # self not targeted → no local re-probe
    assert bus.publish_calls == [({"op": "reload_mcp", "title": "svc"}, ["serve-w1"], None)]
    assert {r["name"] for r in result["results"]} == {"serve-w1"}


async def test_reload_mcp_unknown_title_404(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(live_manifest={"mcp": [{"title": "svc"}]})
    bus = _install(monkeypatch, admin=admin)

    with pytest.raises(NotFoundError, match="unknown mcp title"):
        await runtime_ops.reload_mcp("nope")
    # 404 precedes any broadcast.
    assert bus.publish_calls == []


async def test_reload_mcp_unknown_target_raises_before_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(live_manifest={"mcp": [{"title": "svc"}]})
    bus = _install(monkeypatch, admin=admin)

    with pytest.raises(BadRequestError, match="unknown fleet targets"):
        await runtime_ops.reload_mcp("svc", ["ghost"])
    assert admin.calls == []
    assert bus.publish_calls == []


async def test_reload_mcp_local_apply_raise_aborts_broadcast(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(live_manifest={"mcp": [{"title": "svc"}]}, raise_for="reload_mcp")
    bus = _install(monkeypatch, admin=admin)

    with pytest.raises(RuntimeError, match="reload_mcp failed"):
        await runtime_ops.reload_mcp("svc")
    assert bus.publish_calls == []


async def test_reload_mcp_takes_a_mounted_servers_title(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(results={"reload_mcp": {"title": "acme", "status": "ok"}})
    bus = _install(monkeypatch, admin=admin)
    _mount(monkeypatch, _mounted("acme"), in_reach={"acme"})

    await runtime_ops.reload_mcp("acme")

    assert admin.calls == [("reload_mcp", "acme")]
    assert [call[0] for call in bus.publish_calls] == [{"op": "reload_mcp", "title": "acme"}]


@pytest.mark.parametrize("door", [runtime_ops.reload_mcp, runtime_ops.list_mcp_advertised_tools])
async def test_a_mounted_server_out_of_the_callers_reach_is_an_unknown_title(monkeypatch: pytest.MonkeyPatch, door):
    admin = _Admin()
    bus = _install(monkeypatch, admin=admin)
    _mount(monkeypatch, _mounted("acme"), in_reach=set())

    with pytest.raises(NotFoundError, match=r"^unknown mcp title 'acme'$"):
        await door("acme")

    assert admin.calls == []
    assert bus.publish_calls == []


# -- list_mcp_advertised_tools ----------------------


async def test_a_mounted_servers_advertised_tools_answer_with_its_selection_in_served_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"title": None, "description": None, "selected": True, "bound": False, "unbound_reason": "name_too_long"}
    tools = [{"name": "mail__send", **row}]
    _install(monkeypatch, admin=_Admin(results={"advertised_mcp_tools": tools}))
    _mount(monkeypatch, _mounted("acme_1", name="mail", include=["Send", "gone-one"]), in_reach={"acme_1"})

    answer = await runtime_ops.list_mcp_advertised_tools("acme_1")

    assert answer == {
        "title": "acme_1",
        "display_name": None,
        "owner_display_name": None,
        "include": ["mail__send", "mail__gone_one"],
        "exclude": [],
        "call_timeout_seconds": None,
        "probe_timeout_seconds": None,
        "schema_max_depth": None,
        "tools": tools,
        "unadvertised": ["mail__gone_one"],
    }
    assert McpAdvertisedTools.model_validate(answer).model_dump() == answer


@pytest.mark.parametrize("held_by", ["an entry", "a mounted server"])
async def test_the_advertised_tools_answer_with_the_servers_own_settings(
    monkeypatch: pytest.MonkeyPatch, held_by: str
) -> None:
    own = {"call_timeout_seconds": 600.0, "probe_timeout_seconds": None, "schema_max_depth": 8}
    entries = [{"title": "acme", **own}] if held_by == "an entry" else []
    admin = _Admin(live_manifest={"mcp": entries}, results={"advertised_mcp_tools": []})
    _install(monkeypatch, admin=admin)
    server = _mounted("acme")
    _mount(monkeypatch, replace(server, settings=server.settings.model_copy(update=own)), in_reach={"acme"})

    answer = await runtime_ops.list_mcp_advertised_tools("acme")

    assert {field: answer[field] for field in own} == own


async def test_a_custom_connectors_advertised_tools_answer_with_its_name_and_its_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, admin=_Admin(results={"advertised_mcp_tools": []}))
    _mount(monkeypatch, _mounted_custom("relay_1", display_name="Relay"), in_reach={"relay_1"})
    _own_custom_connectors(monkeypatch, {"relay_1": "u-alice"}, {"u-alice": "Alice"})

    answer = await runtime_ops.list_mcp_advertised_tools("relay_1")

    assert (answer["display_name"], answer["owner_display_name"]) == ("Relay", "Alice")
    assert McpAdvertisedTools.model_validate(answer).model_dump() == answer


# -- reload_failed_mcps -----------------------------


async def test_reload_failed_mcps_untargeted_applies_and_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(results={"reload_failed_mcps": [{"title": "svc", "status": "ok"}]})
    bus = _install(monkeypatch, admin=admin)

    result = await runtime_ops.reload_failed_mcps()

    assert admin.calls == [("reload_failed_mcps",)]
    assert bus.publish_calls == [
        (
            {"op": "reload_failed_mcps"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload=[{"title": "svc", "status": "ok"}]),
        )
    ]
    assert result["results"][0]["payload"] == [{"title": "svc", "status": "ok"}]


# -- deregister_mcp ---------------------------------


async def test_deregister_mcp_untargeted_applies_and_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(results={"deregister_mcp": {"title": "svc", "status": "ok", "removed": ["svc__t"]}})
    bus = _install(monkeypatch, admin=admin)

    result = await runtime_ops.deregister_mcp("svc")

    assert admin.calls == [("deregister_mcp", "svc")]
    assert bus.publish_calls == [
        (
            {"op": "deregister_mcp", "title": "svc"},
            None,
            LocalApplyResult(
                outcome=OpOutcome.applied, payload={"title": "svc", "status": "ok", "removed": ["svc__t"]}
            ),
        )
    ]
    assert result["results"][0]["payload"] == {"title": "svc", "status": "ok", "removed": ["svc__t"]}


# -- destructive / reload-gate / tier metadata -------------------------------


def test_mutating_ops_are_destructive_and_reload_gated() -> None:
    for op in (
        section_ops.set_mcp_config,
        runtime_ops.reload_mcp,
        runtime_ops.update_manifest,
        runtime_ops.reload_failed_mcps,
        runtime_ops.deregister_mcp,
    ):
        meta = operation_metadata_of(op)
        assert meta.destructive is True, meta.name
        assert meta.reload_gated is True, meta.name


def test_update_manifest_is_tier2_and_off_the_default_surface() -> None:
    update_meta = operation_metadata_of(runtime_ops.update_manifest)
    assert update_meta.authority_changing is True
    assert is_tier2(update_meta) is True

    reg = OperationRegistry()
    for op in (runtime_ops.update_manifest, runtime_ops.reload_mcp):
        reg.register(operation_metadata_of(op))

    class _Rec:
        def __init__(self) -> None:
            self.registered: dict[str, Any] = {}

        def tool(self, *, force, name, tags, annotations, meta, tool_refs):
            self.registered[name] = annotations
            return lambda fn: fn

    app = SimpleNamespace(tools=_Rec())
    # Default surface: update_manifest is off (tier-2); reload_mcp projects with a
    # destructiveHint.
    names = project_operations(
        app, ApiToolsConfig(expose_destructive=True), registry=reg, routes=routes_serving_every_operation_of(reg)
    )
    assert "update_manifest" not in names
    assert "reload_mcp" in names
    assert app.tools.registered["reload_mcp"].destructiveHint is True

    # Includable via explicit api_tools.include.
    app2 = SimpleNamespace(tools=_Rec())
    names2 = project_operations(
        app2, ApiToolsConfig(include=["update_manifest"], expose_destructive=True), registry=reg
    )
    assert "update_manifest" in names2
    assert app2.tools.registered["update_manifest"].destructiveHint is True
