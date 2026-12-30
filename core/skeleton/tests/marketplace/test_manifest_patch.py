"""The pure manifest-patch functions, one behaviour per test, across every kind.

``collisions``/``apply_provides``/``remove_provides``/``revert_provides`` are side-effect-free over a
plain manifest dict, so each patch shape (config row, module list, package list,
scalar slot, env-selected no-op) is checked in isolation, plus the convergence and
collision semantics and the final ``Manifest.model_validate`` acceptance.
"""

from __future__ import annotations

import itertools

import pytest
from tai42_contract.plugins import PluginSpec

from tai42_skeleton.app.route_defaults import STUDIO_SPA_ROUTER
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace import manifest_patch
from tai42_skeleton.marketplace.errors import ManifestBindingError, ManifestCollisionError
from tai42_skeleton.marketplace.manifest_patch import (
    apply_provides,
    brought_names,
    collisions,
    remove_provides,
    revert_provides,
    update_provides,
)
from tai42_skeleton.marketplace.row_connectors import refuse_tools_rows_missing_their_connector

from ._specs import connector_item, make_spec, skill_item


def _item(kind: str, name: str, module: str) -> dict:
    item: dict = {"kind": kind, "name": name, "module": module, "description": "d"}
    if kind == "router":
        # A router item now REQUIRES a routes block; manifest patching is orthogonal
        # to route content, so a minimal generic declaration keeps these tests focused.
        item["routes"] = {"base": name, "paths": [{"path": "/ping", "methods": ["GET"], "public": False}]}
    return item


def _shipped_connector(connector_id: str, *sub_services: str) -> dict:
    connector = {**connector_item(connector_id)["connector"]}
    [main] = connector["sub_services"].values()
    connector["sub_services"] = {name: {**main, "id": name} for name in sub_services or ("main",)}
    return connector


# -- apply per kind ----------------------------------------------------------


def test_apply_tool_adds_a_config_row_titled_by_module() -> None:
    spec = make_spec(provides=[_item("tool", "gen-uuid", "pkg.tools.uuid")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["tools"] == [{"title": "pkg.tools.uuid", "module": "pkg.tools.uuid"}]


def test_apply_agent_kind_adds_a_row_of_the_agents_section_and_its_connector() -> None:
    connector = {
        "id": "kind_signin",
        "ways": [
            {
                "id": "form",
                "label": "Key",
                "credential": {
                    "kind": "form",
                    "fields": [{"key": "token", "label": "Token", "target": "env", "secret": True}],
                },
            }
        ],
    }
    spec = make_spec(provides=[{**_item("agent-kind", "engine", "pkg.kinds.engine"), "connector": connector}])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["agents"] == [{"title": "pkg.kinds.engine", "module": "pkg.kinds.engine"}]
    assert [(entry["item"], entry["connector"]["id"]) for entry in manifest["connectors"]] == [
        ("engine", "kind_signin")
    ]


def test_apply_tools_sharing_a_module_coalesce_to_one_entry() -> None:
    spec = make_spec(
        provides=[
            _item("tool", "gen-uuid", "pkg.tools.multi"),
            _item("tool", "gen-ulid", "pkg.tools.multi"),
        ]
    )
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["tools"] == [{"title": "pkg.tools.multi", "module": "pkg.tools.multi"}]


def test_apply_extension_appends_to_module_list() -> None:
    spec = make_spec(provides=[_item("extension", "ext", "pkg.ext")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["extensions_modules"] == ["pkg.ext"]


def test_apply_channel_appends_to_channel_modules() -> None:
    spec = make_spec(provides=[_item("channel", "chan", "pkg.chan")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["channel_modules"] == ["pkg.chan"]


def test_apply_identity_targets_lifecycle_modules() -> None:
    spec = make_spec(provides=[_item("identity", "idp", "pkg.idp")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["lifecycle_modules"] == ["pkg.idp"]


def _connector_spec() -> PluginSpec:
    return make_spec(package=None, contract=None, provides=[connector_item("acme")])


def test_apply_connector_writes_its_installed_entry_alone() -> None:
    # The server of each sub-service is mounted from the installed-connector entry.
    manifest: dict = {}
    apply_provides(manifest, _connector_spec())
    [entry] = manifest["connectors"]
    assert entry["plugin"] == _connector_spec().name
    assert (entry["item"], entry["connector"]["cardinality"], entry["connector"]["id"]) == ("acme", "one", "acme")
    assert set(manifest) == {"connectors"}


@pytest.mark.parametrize(("kind", "declared", "written"), [("tool", "many", "one"), ("channel", "one", "many")])
def test_the_connector_s_cardinality_is_its_item_s_kind_s_whatever_it_declares(
    kind: str, declared: str, written: str
) -> None:
    ships = {**connector_item("acme")["connector"], "cardinality": declared}
    manifest: dict = {}
    apply_provides(manifest, make_spec(provides=[{**_item(kind, "acme", "pkg.acme"), "connector": ships}]))
    [entry] = Manifest.model_validate(manifest).connectors
    assert entry.connector.cardinality == written


def test_connector_collides_on_an_installed_connector_of_the_same_id() -> None:
    spec = _connector_spec()
    manifest: dict = {}
    apply_provides(manifest, spec)
    found = collisions(manifest, spec)
    assert found == ["acme is taken by connector acme"]
    with pytest.raises(ManifestCollisionError):
        apply_provides(manifest, spec)


def test_connector_remove_drops_its_entry_and_is_convergent() -> None:
    spec = _connector_spec()
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert remove_provides(manifest, spec) is True
    assert manifest == {"connectors": []}
    # A second removal is a convergent no-op, never an error.
    assert remove_provides(manifest, spec) is False


def test_a_tool_item_shipping_a_connector_names_it_on_its_row() -> None:
    # A module item that ships a connector: its row binds to ``tools`` naming the connector, and the
    # connector's installed entry lands in ``connectors``.
    tool = _item("tool", "gen-uuid", "pkg.tools.uuid")
    tool["connector"] = {
        "id": "iota",
        "ways": [
            {
                "id": "key",
                "label": "Key",
                "credential": {
                    "kind": "form",
                    "fields": [{"key": "token", "label": "Token", "target": "env", "secret": True}],
                },
            }
        ],
    }
    manifest: dict = {}
    apply_provides(manifest, make_spec(provides=[tool]))
    assert manifest["tools"] == [{"title": "pkg.tools.uuid", "module": "pkg.tools.uuid", "connector": "iota"}]
    assert [entry["connector"]["id"] for entry in manifest["connectors"]] == ["iota"]


def test_apply_webhook_verifier_appends_to_its_module_list() -> None:
    spec = make_spec(provides=[_item("webhook-verifier", "wv", "pkg.wv")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["webhook_verifier_modules"] == ["pkg.wv"]


def test_apply_studio_plugin_appends_the_import_package_the_registry_serves() -> None:
    spec = make_spec(package="tai-studio-ext", provides=[_item("studio-plugin", "sp", "tai_studio_ext")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    # The Studio-plugin registry reads each entry as the import package holding the ``studio/``
    # dist, so the entry is the item's module, never the hyphenated distribution name.
    assert manifest["studio_plugins"] == ["tai_studio_ext"]


def test_apply_scalar_backend_sets_the_slot_to_the_package_root() -> None:
    # The descriptor names the impl submodule where the Backend class lives; the
    # slot must hold the top-level import package, whose __init__ registers the
    # provider and its sibling tool/extension modules that the skeleton whitelists
    # under that root. Naming the submodule leaves the siblings un-whitelisted and
    # aborts boot with CorePluginBootError.
    spec = make_spec(provides=[_item("backend", "rq", "tai42_backend_rq.backend")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["backend_module"] == "tai42_backend_rq"


@pytest.mark.parametrize(
    ("kind", "field", "module", "root"),
    [
        ("storage", "storage_module", "tai42_storage_s3.storage", "tai42_storage_s3"),
        ("monitoring", "monitoring_module", "tai42_monitoring_langfuse.register", "tai42_monitoring_langfuse"),
        ("sandbox", "sandbox_module", "tai42_sandbox_docker.provider", "tai42_sandbox_docker"),
    ],
)
def test_apply_scalar_slot_holds_the_package_root(kind: str, field: str, module: str, root: str) -> None:
    spec = make_spec(provides=[_item(kind, "x", module)])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest[field] == root


def test_apply_scalar_module_already_a_root_is_unchanged() -> None:
    # A descriptor whose module IS the package root (no impl submodule) is written
    # verbatim: the top-level derivation is idempotent.
    spec = make_spec(provides=[_item("storage", "local", "tai42_storage_local")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["storage_module"] == "tai42_storage_local"


# -- router/middleware ordering-aware module_list ----------------------------


def test_apply_router_inserts_before_the_spa_catch_all() -> None:
    # A plugin router must land BEFORE the SPA catch-all, else its routes are dead
    # (the catch-all matches every path).
    spec = make_spec(provides=[_item("router", "r", "pkg.routers.r")])
    manifest = {"routers_modules": ["tai42_skeleton.routers.agents", STUDIO_SPA_ROUTER]}
    apply_provides(manifest, spec)
    assert manifest["routers_modules"] == [
        "tai42_skeleton.routers.agents",
        "pkg.routers.r",
        STUDIO_SPA_ROUTER,
    ]


def test_apply_router_plain_appends_when_catch_all_absent() -> None:
    # No catch-all in the list (the loader owns its placement under all/api) → the
    # router plain-appends.
    spec = make_spec(provides=[_item("router", "r", "pkg.routers.r")])
    manifest = {"routers_modules": ["tai42_skeleton.routers.agents"]}
    apply_provides(manifest, spec)
    assert manifest["routers_modules"] == ["tai42_skeleton.routers.agents", "pkg.routers.r"]


def test_apply_router_into_empty_list_appends() -> None:
    spec = make_spec(provides=[_item("router", "r", "pkg.routers.r")])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["routers_modules"] == ["pkg.routers.r"]


def test_apply_two_routers_keep_relative_order_before_catch_all() -> None:
    spec = make_spec(
        provides=[
            _item("router", "r1", "pkg.routers.r1"),
            _item("router", "r2", "pkg.routers.r2"),
        ]
    )
    manifest = {"routers_modules": [STUDIO_SPA_ROUTER]}
    apply_provides(manifest, spec)
    assert manifest["routers_modules"] == ["pkg.routers.r1", "pkg.routers.r2", STUDIO_SPA_ROUTER]


def test_remove_router_leaves_the_catch_all_last() -> None:
    spec = make_spec(provides=[_item("router", "r", "pkg.routers.r")])
    manifest = {"routers_modules": ["pkg.routers.r", STUDIO_SPA_ROUTER]}
    assert remove_provides(manifest, spec) is True
    assert manifest["routers_modules"] == [STUDIO_SPA_ROUTER]


def test_apply_middleware_plain_appends_to_middlewares_modules() -> None:
    # MIDDLEWARE has no catch-all; it plain-appends (no ordering rule).
    spec = make_spec(provides=[_item("middleware", "m", "pkg.mw.m")])
    manifest = {"middlewares_modules": ["pkg.mw.first"]}
    apply_provides(manifest, spec)
    assert manifest["middlewares_modules"] == ["pkg.mw.first", "pkg.mw.m"]


def test_router_collides_when_already_present() -> None:
    spec = make_spec(provides=[_item("router", "r", "pkg.routers.r")])
    manifest = {"routers_modules": ["pkg.routers.r", STUDIO_SPA_ROUTER]}
    assert collisions(manifest, spec) == ["routers_modules already contains 'pkg.routers.r'"]


# -- collisions per field shape ----------------------------------------------


def test_config_row_collides_on_existing_module() -> None:
    spec = make_spec(provides=[_item("tool", "gen-uuid", "pkg.tools.uuid")])
    manifest = {"tools": [{"title": "other", "module": "pkg.tools.uuid"}]}
    found = collisions(manifest, spec)
    assert found == ["tools entry with module 'pkg.tools.uuid' already exists"]


def test_config_row_collides_on_existing_title() -> None:
    spec = make_spec(provides=[_item("tool", "gen-uuid", "pkg.tools.uuid")])
    # An existing entry whose TITLE equals the incoming module is a collision too.
    manifest = {"tools": [{"title": "pkg.tools.uuid", "module": "something.else"}]}
    assert collisions(manifest, spec) == ["tools entry with module 'pkg.tools.uuid' already exists"]


def test_module_list_collides_on_exact_string() -> None:
    spec = make_spec(provides=[_item("extension", "ext", "pkg.ext")])
    manifest = {"extensions_modules": ["pkg.ext"]}
    assert collisions(manifest, spec) == ["extensions_modules already contains 'pkg.ext'"]


def test_scalar_collides_when_slot_is_truthy() -> None:
    spec = make_spec(provides=[_item("backend", "be", "pkg.backend")])
    manifest = {"backend_module": "existing_pkg"}
    found = collisions(manifest, spec)
    assert found == ["backend_module is already set to 'existing_pkg' (cannot install 'pkg')"]


def test_empty_scalar_slot_is_not_a_collision() -> None:
    # The example manifest uses "" for an unset scalar slot; "" is falsy, so no clash.
    spec = make_spec(provides=[_item("backend", "be", "pkg.backend")])
    assert collisions({"backend_module": ""}, spec) == []


def test_scalar_self_conflict_two_distinct_roots_one_slot_is_a_collision() -> None:
    # One spec providing two backend items whose top-level packages differ is a
    # self-conflict for the single backend slot: a last-write-wins apply would
    # silently drop the first root. (Two items sharing one root collapse to that
    # root — the package import registers both, so the slot names it once.)
    spec = make_spec(
        provides=[
            _item("backend", "be-a", "pkg_a.backend"),
            _item("backend", "be-b", "pkg_b.backend"),
        ]
    )
    found = collisions({}, spec)
    assert found == ["backend_module is a single-module slot but this plugin provides 'pkg_a', 'pkg_b'"]


def test_scalar_self_conflict_blocks_apply() -> None:
    spec = make_spec(
        provides=[
            _item("backend", "be-a", "pkg_a.backend"),
            _item("backend", "be-b", "pkg_b.backend"),
        ]
    )
    manifest: dict = {}
    with pytest.raises(ManifestCollisionError, match="single-module slot"):
        apply_provides(manifest, spec)
    # Nothing was written — no silent last-write-wins drop.
    assert "backend_module" not in manifest


def test_apply_raises_listing_every_collision() -> None:
    spec = make_spec(
        provides=[
            _item("tool", "gen-uuid", "pkg.tools.uuid"),
            _item("extension", "ext", "pkg.ext"),
        ]
    )
    manifest = {"tools": [{"title": "t", "module": "pkg.tools.uuid"}], "extensions_modules": ["pkg.ext"]}
    with pytest.raises(ManifestCollisionError) as exc:
        apply_provides(manifest, spec)
    assert "pkg.tools.uuid" in str(exc.value)
    assert "pkg.ext" in str(exc.value)


# -- remove semantics --------------------------------------------------------


def test_remove_drops_exactly_the_specs_references() -> None:
    spec = make_spec(provides=[_item("tool", "gen-uuid", "pkg.tools.uuid")])
    manifest = {"tools": [{"title": "pkg.tools.uuid", "module": "pkg.tools.uuid"}, {"title": "keep", "module": "keep"}]}
    changed = remove_provides(manifest, spec)
    assert changed is True
    assert manifest["tools"] == [{"title": "keep", "module": "keep"}]


def test_remove_is_convergent_second_run_returns_false() -> None:
    spec = make_spec(provides=[_item("extension", "ext", "pkg.ext")])
    manifest = {"extensions_modules": ["pkg.ext"]}
    assert remove_provides(manifest, spec) is True
    assert remove_provides(manifest, spec) is False


def test_remove_drops_a_tools_entry_by_module_even_when_title_was_edited() -> None:
    spec = make_spec(provides=[_item("tool", "gen-uuid", "pkg.tools.uuid")])
    # An operator renamed the title; removal still matches on module (a leftover
    # entry would brick the next boot after the pip uninstall).
    manifest = {"tools": [{"title": "operator-renamed", "module": "pkg.tools.uuid"}]}
    assert remove_provides(manifest, spec) is True
    assert manifest["tools"] == []


def test_remove_leaves_a_foreign_scalar_value_alone() -> None:
    spec = make_spec(provides=[_item("backend", "be", "pkg.backend")])
    # The operator replaced the slot with a different package; removal must not clear it.
    manifest = {"backend_module": "operator_replacement"}
    assert remove_provides(manifest, spec) is False
    assert manifest["backend_module"] == "operator_replacement"


def test_remove_clears_a_scalar_still_holding_the_specs_package_root() -> None:
    # Uninstall matches the package root that apply wrote, not the descriptor's
    # impl submodule.
    spec = make_spec(provides=[_item("backend", "be", "pkg.backend")])
    manifest = {"backend_module": "pkg"}
    assert remove_provides(manifest, spec) is True
    assert manifest["backend_module"] is None


# -- revert ------------------------------------------------------------------


def test_revert_of_an_install_drops_its_references_and_the_fields_it_created() -> None:
    spec = make_spec(provides=[_item("tool", "t", "pkg.tools.t"), _item("backend", "be", "pkg.backend")])
    manifest: dict = {"agents": []}
    undo = apply_provides(manifest, spec)
    revert_provides(manifest, undo)
    assert manifest == {"agents": []}


def test_revert_of_an_install_keeps_an_entry_another_edit_added_meanwhile() -> None:
    spec = make_spec(provides=[_item("tool", "t", "pkg.tools.t")])
    manifest: dict = {}
    undo = apply_provides(manifest, spec)
    manifest["tools"].append({"title": "kept", "module": "kept_mod"})
    revert_provides(manifest, undo)
    assert manifest == {"tools": [{"title": "kept", "module": "kept_mod"}]}


def test_revert_of_an_update_puts_the_old_entries_back_where_and_as_they_were() -> None:
    old = make_spec(provides=[_item("tool", "t", "pkg.tools.old"), _item("backend", "be", "pkg.backend")])
    new = make_spec(provides=[_item("tool", "t", "pkg.tools.new"), _item("backend", "be", "next.backend")])
    edited = {"title": "pkg.tools.old", "module": "pkg.tools.old", "include": ["a"]}
    manifest: dict = {"tools": [{"title": "x", "module": "x"}, edited, {"title": "y", "module": "y"}]}
    manifest["backend_module"] = "pkg"
    undo = update_provides(manifest, old, new)
    manifest["tools"].append({"title": "kept", "module": "kept_mod"})
    revert_provides(manifest, undo)
    assert manifest == {
        "tools": [
            {"title": "x", "module": "x"},
            edited,
            {"title": "y", "module": "y"},
            {"title": "kept", "module": "kept_mod"},
        ],
        "backend_module": "pkg",
    }


def test_revert_puts_an_entry_back_before_its_next_neighbour_when_an_earlier_one_went_meanwhile() -> None:
    old = make_spec(provides=[_item("tool", "t", "pkg.tools.old")])
    new = make_spec(provides=[_item("tool", "t", "pkg.tools.new")])
    old_row = {"title": "pkg.tools.old", "module": "pkg.tools.old"}
    manifest: dict = {"tools": [{"title": "a", "module": "a"}, old_row, {"title": "b", "module": "b"}]}
    undo = update_provides(manifest, old, new)
    manifest["tools"] = [entry for entry in manifest["tools"] if entry["module"] != "a"]
    revert_provides(manifest, undo)
    assert manifest["tools"] == [old_row, {"title": "b", "module": "b"}]


def test_revert_puts_a_router_back_before_the_spa_catch_all_when_an_earlier_one_went_meanwhile() -> None:
    old = make_spec(provides=[_item("router", "r", "pkg.routers.old")])
    new = make_spec(provides=[_item("router", "r", "pkg.routers.new")])
    manifest: dict = {"routers_modules": ["q.routers.q", "pkg.routers.old", STUDIO_SPA_ROUTER]}
    undo = update_provides(manifest, old, new)
    manifest["routers_modules"].remove("q.routers.q")
    revert_provides(manifest, undo)
    assert manifest["routers_modules"] == ["pkg.routers.old", STUDIO_SPA_ROUTER]


def test_revert_keeps_a_restored_router_before_the_spa_catch_all_when_its_neighbour_moved_after_it() -> None:
    old = make_spec(provides=[_item("router", "r", "pkg.routers.old")])
    new = make_spec(provides=[_item("router", "r", "pkg.routers.new")])
    manifest: dict = {"routers_modules": ["q.routers.q", "pkg.routers.old", STUDIO_SPA_ROUTER]}
    undo = update_provides(manifest, old, new)
    manifest["routers_modules"] = [STUDIO_SPA_ROUTER, "pkg.routers.new", "q.routers.q"]
    revert_provides(manifest, undo)
    assert manifest["routers_modules"] == ["pkg.routers.old", STUDIO_SPA_ROUTER, "q.routers.q"]


def test_revert_puts_a_run_of_displaced_entries_back_in_order() -> None:
    old = make_spec(provides=[_item("extension", "e1", "pkg.ext.one"), _item("extension", "e2", "pkg.ext.two")])
    new = make_spec(provides=[_item("extension", "e", "pkg.ext.next")])
    manifest: dict = {"extensions_modules": ["head", "pkg.ext.one", "pkg.ext.two"]}
    undo = update_provides(manifest, old, new)
    manifest["extensions_modules"].append("tail")
    revert_provides(manifest, undo)
    assert manifest["extensions_modules"] == ["head", "pkg.ext.one", "pkg.ext.two", "tail"]


def test_revert_refuses_to_put_back_an_entry_another_edit_already_restored() -> None:
    old = make_spec(provides=[_item("tool", "t", "pkg.tools.old")])
    new = make_spec(provides=[_item("tool", "t", "pkg.tools.new")])
    manifest: dict = {"tools": [{"title": "pkg.tools.old", "module": "pkg.tools.old"}]}
    undo = update_provides(manifest, old, new)
    manifest["tools"].append({"title": "again", "module": "pkg.tools.old"})
    with pytest.raises(ManifestCollisionError, match=r"pkg\.tools\.old"):
        revert_provides(manifest, undo)


def test_revert_refuses_to_overwrite_a_slot_another_edit_set() -> None:
    old = make_spec(provides=[_item("backend", "be", "pkg.backend")])
    new = make_spec(provides=[_item("backend", "be", "next.backend")])
    manifest: dict = {"backend_module": "pkg"}
    undo = update_provides(manifest, old, new)
    manifest["backend_module"] = "operator_replacement"
    with pytest.raises(ManifestCollisionError, match="operator_replacement"):
        revert_provides(manifest, undo)


# -- skill entry ---------------------------------------------------------------


def _skill_spec(version: str = "1.0.0", *, description: str = "Take notes") -> PluginSpec:
    return make_spec(version=version, provides=[skill_item(description=description)])


def test_apply_skill_appends_its_name_the_installed_version_and_its_description() -> None:
    manifest: dict = {}
    apply_provides(manifest, _skill_spec("1.2.0"))
    assert manifest == {"skills": [{"name": "notes", "version": "1.2.0", "description": "Take notes"}]}
    assert Manifest.model_validate(manifest).skills[0].version == "1.2.0"


def test_skill_collides_on_a_hand_written_entry_of_the_same_name() -> None:
    manifest: dict = {"skills": [{"name": "notes", "version": "0.1", "description": "mine"}]}
    assert collisions(manifest, _skill_spec()) == ["skills entry named 'notes' already exists"]
    with pytest.raises(ManifestCollisionError, match="skills entry named 'notes' already exists"):
        apply_provides(manifest, _skill_spec())
    assert manifest == {"skills": [{"name": "notes", "version": "0.1", "description": "mine"}]}


def test_skill_collides_on_an_installed_entry_of_the_same_name() -> None:
    manifest: dict = {}
    apply_provides(manifest, _skill_spec("1.0.0"))
    assert collisions(manifest, _skill_spec("2.0.0")) == ["skills entry named 'notes' already exists"]


def test_remove_skill_drops_its_entry_by_name_and_is_convergent() -> None:
    other = {"name": "other", "version": "3.0", "description": "kept"}
    manifest: dict = {"skills": [{"name": "notes", "version": "0.9", "description": "edited"}, other]}
    assert remove_provides(manifest, _skill_spec()) is True
    assert manifest == {"skills": [other]}
    assert remove_provides(manifest, _skill_spec()) is False


def test_update_swaps_the_skill_entry_to_the_new_version_and_its_revert_puts_the_old_back() -> None:
    old_entry = {"name": "notes", "version": "1.0.0", "description": "Take notes"}
    manifest: dict = {"skills": [old_entry]}
    undo = update_provides(manifest, _skill_spec("1.0.0"), _skill_spec("2.0.0", description="Take better notes"))
    assert manifest == {"skills": [{"name": "notes", "version": "2.0.0", "description": "Take better notes"}]}
    revert_provides(manifest, undo)
    assert manifest == {"skills": [old_entry]}


def test_revert_of_a_skill_install_drops_its_entry_and_the_field_it_created() -> None:
    manifest: dict = {}
    undo = apply_provides(manifest, _skill_spec())
    revert_provides(manifest, undo)
    assert manifest == {}


# -- env-selected config: documented no-op across all three ------------------


def test_config_kind_is_a_no_op_everywhere() -> None:
    spec = make_spec(provides=[_item("config", "vault", "pkg.config.vault")])
    manifest: dict = {}
    assert collisions(manifest, spec) == []
    apply_provides(manifest, spec)
    assert manifest == {}  # nothing applied — pip install/uninstall is the registration
    assert remove_provides(manifest, spec) is False


# -- unknown kind ------------------------------------------------------------


def test_unknown_kind_raises_binding_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # A kind with no binding is contract drift; the mapping is patched to drop the
    # tool binding so the loud raise is exercised rather than silently skipped. The
    # typed error maps to a server-side 500 at the operation boundary, never a 400.
    spec = make_spec(provides=[_item("tool", "gen-uuid", "pkg.tools.uuid")])
    monkeypatch.setattr(manifest_patch, "KIND_MANIFEST_BINDINGS", {})
    with pytest.raises(ManifestBindingError, match="no manifest binding"):
        collisions({}, spec)


# -- the patched dict validates ----------------------------------------------


def test_patched_manifest_validates() -> None:
    spec = make_spec(
        provides=[
            _item("tool", "gen-uuid", "pkg.tools.uuid"),
            _item("extension", "ext", "pkg.ext"),
            _item("backend", "be", "pkg.backend"),
        ]
    )
    manifest: dict = {}
    apply_provides(manifest, spec)
    # A malformed compose would raise here; the patched dict must be a valid Manifest.
    Manifest.model_validate(manifest)


# -- composed: the installed scalar slot boots the skeleton loader -----------


@pytest.mark.parametrize(
    ("kind", "field", "impl_module", "sibling_module"),
    [
        ("backend", "backend_module", "tai42_backend_rq.backend", "tai42_backend_rq.tools"),
        ("monitoring", "monitoring_module", "tai42_monitoring_x.register", "tai42_monitoring_x.tools"),
        ("storage", "storage_module", "tai42_storage_x.storage", "tai42_storage_x.tools"),
        ("sandbox", "sandbox_module", "tai42_sandbox_x.provider", "tai42_sandbox_x.tools"),
    ],
)
def test_installed_scalar_slot_whitelists_the_plugins_sibling_modules(
    kind: str, field: str, impl_module: str, sibling_module: str
) -> None:
    # The composed consumer path: the marketplace write (apply_provides) feeds the
    # skeleton manifest loader. Importing a scalar plugin runs its package __init__,
    # which imports sibling tool/extension modules; each @app.tool call there consults
    # should_include_tool with the SIBLING module path. The loader whitelists every
    # module under the slot's package root (_is_plugin_module), so the sibling passes.
    # On the unfixed write the slot names the impl SUBMODULE, the sibling falls outside
    # the whitelist, and should_include_tool raises "not found in manifest" — the exact
    # ImportError the boot wraps as CorePluginBootError, aborting a marketplace-installed
    # backend/monitoring/storage/sandbox plugin.
    spec = make_spec(provides=[_item(kind, "x", impl_module)])
    manifest_dict: dict = {}
    apply_provides(manifest_dict, spec)
    assert manifest_dict[field] == impl_module.partition(".")[0]
    manifest = Manifest.model_validate(manifest_dict)
    assert manifest.should_include_tool("x_probe", sibling_module) is True


# -- update: the operator's keys on a row ------------------------------------


def test_update_keeps_the_selection_and_extensions_of_a_tools_row_and_takes_every_other_key_from_the_new_spec() -> None:
    old = make_spec(provides=[_item("tool", "t", "pkg.tools.t")])
    new = make_spec(
        version="2.0.0", provides=[{**_item("tool", "t", "pkg.tools.t"), "connector": _shipped_connector("line")}]
    )
    kept = {"include": ["read"], "exclude": ["drop"], "extensions": {"read": [["confirm"]]}}
    row = {"title": "renamed", "module": "pkg.tools.t", "connector": "stale", **kept}
    manifest: dict = {"tools": [{"title": "x", "module": "x"}, row]}
    undo = update_provides(manifest, old, new)
    assert manifest["tools"] == [
        {"title": "x", "module": "x"},
        {"title": "pkg.tools.t", "module": "pkg.tools.t", "connector": "line", **kept},
    ]
    revert_provides(manifest, undo)
    assert manifest["tools"] == [{"title": "x", "module": "x"}, row]


def test_update_keeps_the_selection_of_an_agents_row() -> None:
    old = make_spec(provides=[_item("agent-kind", "engine", "pkg.kinds.engine")])
    new = make_spec(version="2.0.0", provides=[_item("agent-kind", "engine", "pkg.kinds.engine")])
    row = {"title": "pkg.kinds.engine", "module": "pkg.kinds.engine", "include": ["a"], "exclude": ["b"]}
    manifest: dict = {"agents": [dict(row)]}
    update_provides(manifest, old, new)
    assert manifest["agents"] == [row]


def test_update_adds_no_operator_key_to_a_row_that_had_none() -> None:
    old = make_spec(provides=[_item("tool", "t", "pkg.tools.t")])
    new = make_spec(version="2.0.0", provides=[_item("tool", "t", "pkg.tools.t"), _item("tool", "u", "pkg.tools.u")])
    manifest: dict = {}
    apply_provides(manifest, old)
    update_provides(manifest, old, new)
    assert manifest["tools"] == [
        {"title": "pkg.tools.t", "module": "pkg.tools.t"},
        {"title": "pkg.tools.u", "module": "pkg.tools.u"},
    ]


# -- items sharing a module --------------------------------------------------


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_the_one_row_of_a_shared_module_names_the_connector_its_items_declare_in_any_order(
    order: tuple[int, ...],
) -> None:
    items = [
        _item("tool", "plain", "pkg.tools.multi"),
        {**_item("tool", "ships", "pkg.tools.multi"), "connector": _shipped_connector("line")},
        {**_item("tool", "uses", "pkg.tools.multi"), "uses_connector": "line"},
    ]
    spec = make_spec(provides=[items[index] for index in order])
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert manifest["tools"] == [{"title": "pkg.tools.multi", "module": "pkg.tools.multi", "connector": "line"}]
    refuse_tools_rows_missing_their_connector(Manifest.model_validate(manifest), [spec])


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_items_of_one_module_declaring_different_connectors_collide_in_any_order(order: tuple[int, ...]) -> None:
    # One row names one connector: writing either would hand the other item's tools the wrong connection.
    items = [
        _item("tool", "plain", "pkg.tools.multi"),
        {**_item("tool", "one", "pkg.tools.multi"), "uses_connector": "line_a"},
        {**_item("tool", "two", "pkg.tools.multi"), "uses_connector": "line_b"},
    ]
    spec = make_spec(provides=[items[index] for index in order])
    manifest: dict = {}
    [found] = collisions(manifest, spec)
    assert found.startswith("tools entry with module 'pkg.tools.multi' names one connector but this plugin's items")
    assert "'line_a'" in found
    assert "'line_b'" in found
    with pytest.raises(ManifestCollisionError, match="names one connector"):
        apply_provides(manifest, spec)
    assert manifest == {}


# -- the names a spec takes in the one list ----------------------------------


def test_two_items_of_one_name_each_install_their_own_connector() -> None:
    spec = make_spec(
        provides=[
            {**_item("tool", "relay", "pkg.tools.relay"), "connector": _shipped_connector("line_a", "api")},
            {**_item("agent-kind", "relay", "pkg.kinds.relay"), "connector": _shipped_connector("line_b", "api")},
        ]
    )
    manifest: dict = {}
    apply_provides(manifest, spec)
    assert [(entry.connector.id, list(entry.connector.sub_services)) for entry in _installed(manifest)] == [
        ("line_a", ["api"]),
        ("line_b", ["api"]),
    ]


def _installed(manifest: dict) -> list:
    return Manifest.model_validate(manifest).connectors


def _connector_plugin(connector: dict, version: str = "1.0.0") -> PluginSpec:
    return make_spec(version=version, provides=[{**_item("tool", "t", "pkg.tools.t"), "connector": connector}])


def test_a_connector_brings_its_id_and_each_of_several_servers_titles() -> None:
    assert brought_names(_connector_plugin(_shipped_connector("line", "mail", "files"))) == [
        "line",
        "line_mail",
        "line_files",
    ]
    assert brought_names(_connector_plugin(_shipped_connector("line", "mail"))) == ["line"]


def test_an_update_brings_the_names_the_installed_version_does_not_hold() -> None:
    old = _connector_plugin(_shipped_connector("line", "mail", "files"))
    new = _connector_plugin(_shipped_connector("line", "mail", "notes"), "2.0.0")
    assert brought_names(new, old) == ["line_notes"]


def test_every_taken_name_a_connector_brings_is_refused_naming_its_holder() -> None:
    spec = _connector_plugin(_shipped_connector("line", "mail", "files"))
    holders = {"line": "preset line", "line_files": "the platform"}
    manifest: dict = {}
    assert collisions(manifest, spec, holders) == [
        "line is taken by preset line",
        "line_files is taken by the platform",
    ]
    with pytest.raises(ManifestCollisionError, match="line is taken by preset line"):
        apply_provides(manifest, spec, holders)
    assert manifest == {}


def test_a_connector_collides_with_a_hand_written_mcp_title_as_it_is_served() -> None:
    manifest: dict = {"mcp": [{"title": "Line-Mail", "config": {"command": "x"}}]}
    spec = _connector_plugin(_shipped_connector("line", "mail", "files"))
    assert collisions(manifest, spec) == ["line_mail is taken by the manifest entry Line-Mail"]


def test_an_update_refuses_a_taken_name_the_new_version_adds() -> None:
    old = _connector_plugin(_shipped_connector("line"))
    new = _connector_plugin(_shipped_connector("line", "main", "files"), "2.0.0")
    manifest: dict = {}
    apply_provides(manifest, old)
    with pytest.raises(ManifestCollisionError, match=r"^line_files is taken by preset line_files$"):
        update_provides(manifest, old, new, {"line_files": "preset line_files"})
