"""The installer's declared-route pre-flight and the preview door.

The route pre-flight resolves each item's mount base (default, stored, or operator
override), collision-checks every declared route against an injected live-registry
ownership set, enforces the reserved-prefix rule on public rows, and gates public
routes behind explicit acceptance — an install requires acceptance of every public
row, an update only of rows not already approved. The preview reports the same
picture with no side effects. Every seam is a recording fake; the ownership set and
reserved prefixes are injected so each case is deterministic.
"""

from __future__ import annotations

import importlib.metadata
from typing import Any

import pytest
from tai42_contract.plugins import PluginSpec

from tai42_skeleton.app.mount_map import MountMapError
from tai42_skeleton.app.route_registry.metadata import CrossOwnerRouteCollisionError
from tai42_skeleton.app.route_shapes import parse_shape
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.config.service.results import PersistedChange
from tai42_skeleton.marketplace import candidate as candidate_module
from tai42_skeleton.marketplace.errors import (
    ConnectorDeclarationError,
    InstallStateError,
    ManifestCollisionError,
    ManifestRefusedError,
    PipUnavailableError,
    PluginsDirError,
    PublicRoutesNotAcceptedError,
    ReservedRoutePrefixError,
    RouteCollisionError,
    RouteMountError,
)
from tai42_skeleton.marketplace.routes import (
    OwnedRoute,
    find_collisions,
    reserved_public_offenders,
    resolve_mounts,
    resolved_routes,
)

from ._installer_fakes import Harness
from ._specs import make_resolved, make_spec, mcp_server_item, router_item, tool_item


def _owned(path: str, methods: list[str], *, label: str = "core", ref: str | None = None) -> OwnedRoute:
    """One already-owned registry route for the injected ownership set."""
    return OwnedRoute(shape=parse_shape(path), methods=frozenset(methods), owner_label=label, owner_ref=ref, path=path)


def _reserved() -> list[str]:
    """The injected reserved never-public prefixes."""
    return ["/api/auth"]


@pytest.fixture(autouse=True)
def _stamp_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    # The attribution write stamps the running core versions; pin them so a full
    # install through the harness needs no live distribution metadata.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")


def _router_spec(*, base: str = "relay", paths: list[dict[str, Any]] | None = None):
    return make_spec(
        namespace="acme", name="relay", package="acme-relay", provides=[router_item(base=base, paths=paths)]
    )


# -- collision matrix --------------------------------------------------------


async def test_install_collides_with_a_core_route() -> None:
    h = Harness()
    spec = _router_spec(paths=[{"path": "/status", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=lambda: [_owned("/api/relay/status", ["GET"])], reserved_prefixes=_reserved)

    with pytest.raises(RouteCollisionError) as exc:
        await inst.install("acme/relay")

    (collision,) = exc.value.collisions
    assert collision["full_path"] == "/api/relay/status"
    assert collision["conflict_owner"] == "core"
    assert collision["conflict_path"] == "/api/relay/status"
    # The clash is caught BEFORE pip — nothing installed.
    assert h.pip.calls == []
    assert h.store.record_calls == []


async def test_install_collides_with_another_installed_plugin() -> None:
    h = Harness()
    spec = _router_spec(paths=[{"path": "/status", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(spec)
    owned = [_owned("/api/relay/status", ["GET"], label="plugin:acme/other", ref="acme/other")]
    inst = h.installer(owned_routes=lambda: owned, reserved_prefixes=_reserved)

    with pytest.raises(RouteCollisionError) as exc:
        await inst.install("acme/relay")

    assert exc.value.collisions[0]["conflict_owner"] == "plugin:acme/other"


async def test_install_template_overlaps_a_concrete_owned_route() -> None:
    # A declared template segment overlaps a concrete owned path on the same method.
    h = Harness()
    spec = _router_spec(paths=[{"path": "/{anything}", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=lambda: [_owned("/api/relay/ping", ["GET"])], reserved_prefixes=_reserved)

    with pytest.raises(RouteCollisionError):
        await inst.install("acme/relay")


async def test_install_no_collision_when_methods_are_disjoint() -> None:
    # Same shape, disjoint methods is not a collision — the authed POST installs
    # cleanly beside a core GET on the same path (no public rows to accept).
    h = Harness()
    spec = _router_spec(paths=[{"path": "/status", "methods": ["POST"], "public": False}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=lambda: [_owned("/api/relay/status", ["GET"])], reserved_prefixes=_reserved)

    result = await inst.install("acme/relay")
    assert result["routes"] == [
        {"item": "relay", "full_path": "/api/relay/status", "methods": ["POST"], "public": False}
    ]


def _two_routers(**bases: str):
    """A plugin of two routers, ``first`` and ``second``, each serving ``GET /status`` at its base."""
    paths = [{"path": "/status", "methods": ["GET"], "public": False}]
    return make_spec(
        namespace="acme",
        name="relay",
        package="acme-relay",
        provides=[
            router_item(name=name, module=f"acme_relay.{name}", base=base, paths=paths) for name, base in bases.items()
        ],
    )


_ONE_ADDRESS = [
    {
        "item": item,
        "full_path": "/api/relay/status",
        "methods": ["GET"],
        "conflict_owner": f"this plugin's item {other}",
        "conflict_path": "/api/relay/status",
    }
    for item, other in (("first", "second"), ("second", "first"))
]


async def test_an_install_that_mounts_two_items_on_one_address_is_refused() -> None:
    h = Harness()
    h.registry.resolved = make_resolved(_two_routers(first="relay", second="relay-2"))
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    with pytest.raises(RouteCollisionError) as exc:
        await inst.install("acme/relay", route_mounts={"second": "relay"})

    assert exc.value.collisions == _ONE_ADDRESS
    assert h.pip.calls == []


async def test_an_update_that_moves_an_item_onto_another_item_s_address_is_refused() -> None:
    h = Harness()
    old = _two_routers(first="relay", second="relay-2")
    h.store.preload(old, version="1.0.0")
    h.store.rows[old.ref] = h.store.rows[old.ref].model_copy(
        update={"route_mounts": {"first": "relay", "second": "relay-2"}}
    )
    h.registry.resolved = make_resolved(old, version="2.0.0")
    owned = [
        _owned(f"/api/{base}/status", ["GET"], label="plugin:acme/relay", ref="acme/relay")
        for base in ("relay", "relay-2")
    ]
    inst = h.installer(owned_routes=lambda: owned, reserved_prefixes=_reserved)

    with pytest.raises(RouteCollisionError) as exc:
        await inst.update("acme/relay", route_mounts={"second": "relay"})

    assert exc.value.collisions == _ONE_ADDRESS
    assert h.pip.calls == []


# -- reserved prefix ---------------------------------------------------------


async def test_install_public_route_under_reserved_prefix_is_refused() -> None:
    h = Harness()
    spec = _router_spec(base="auth", paths=[{"path": "/login", "methods": ["POST"], "public": True}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    with pytest.raises(ReservedRoutePrefixError) as exc:
        await inst.install("acme/relay", accept_public_routes=True)

    assert exc.value.offenders == ["/api/auth/login"]
    assert h.pip.calls == []


async def test_install_authed_route_under_reserved_prefix_is_allowed() -> None:
    # The reserved prefix bars only PUBLIC rows; an authed route mounts there fine.
    h = Harness()
    spec = _router_spec(base="auth", paths=[{"path": "/users", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    result = await inst.install("acme/relay")
    assert result["routes"][0]["full_path"] == "/api/auth/users"


def test_reserved_public_offenders_canonicalizes_the_full_path() -> None:
    # Defense-in-depth: a public route whose RAW resolved path is
    # /api/relay/../auth/keys falls under the reserved /api/auth ONLY after
    # dot-resolution. The audit canonicalizes before comparing, so "reserved always
    # wins" holds — matching the boot mount-map audit and the runtime verifier. A raw
    # startswith comparison would miss it.
    from tai42_skeleton.marketplace.routes import ResolvedRoute

    route = ResolvedRoute(
        item="web",
        kind="router",
        base="relay/..",
        default_base="relay",
        path="/keys",
        full_path="/api/relay/../auth/keys",
        methods=("GET",),
        public=True,
    )
    assert reserved_public_offenders([route], ["/api/auth"]) == [route]
    # A public route whose canonical path is offside is left alone (no over-reject).
    assert reserved_public_offenders([route], ["/api/nope"]) == []


# -- public acceptance -------------------------------------------------------


async def test_install_public_route_needs_acceptance() -> None:
    h = Harness()
    spec = _router_spec(
        paths=[
            {"path": "/status", "methods": ["GET"], "public": True},
            {"path": "/events", "methods": ["POST"], "public": False},
        ]
    )
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    with pytest.raises(PublicRoutesNotAcceptedError) as exc:
        await inst.install("acme/relay")

    # Only the public row is listed; the authed one never needs acceptance.
    assert exc.value.public_routes == [{"item": "relay", "full_path": "/api/relay/status", "methods": ["GET"]}]
    assert h.pip.calls == []


async def test_install_with_acceptance_persists_mounts_and_reports_routes() -> None:
    h = Harness()
    spec = _router_spec(paths=[{"path": "/status", "methods": ["GET"], "public": True}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    result = await inst.install("acme/relay", route_mounts={"relay": "channels/relay-2"}, accept_public_routes=True)

    # The resolved per-item base is persisted for the boot mount-map.
    assert h.store.record_calls[-1][-1] == {"relay": "channels/relay-2"}
    row = h.store.rows["acme/relay"]
    assert row.route_mounts == {"relay": "channels/relay-2"}
    # The receipt lists the mounted route at the remapped base.
    assert result["routes"] == [
        {"item": "relay", "full_path": "/api/channels/relay-2/status", "methods": ["GET"], "public": True}
    ]


async def test_install_unknown_mount_item_is_a_bad_request() -> None:
    h = Harness()
    spec = _router_spec(paths=[{"path": "/status", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    with pytest.raises(RouteMountError):
        await inst.install("acme/relay", route_mounts={"nope": "somewhere"})
    assert h.pip.calls == []


async def test_install_bad_mount_base_is_a_bad_request() -> None:
    h = Harness()
    spec = _router_spec(paths=[{"path": "/status", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    with pytest.raises(RouteMountError):
        await inst.install("acme/relay", route_mounts={"relay": "/leading-slash"})


# -- update: public delta + surviving-item base ------------------------------


def _preload_relay(
    h: Harness, *, base: str = "relay", paths: list[dict[str, Any]], route_mounts: dict[str, str]
) -> None:
    old = _router_spec(base=base, paths=paths)
    h.store.preload(old, version="1.0.0")
    h.store.rows[old.ref] = h.store.rows[old.ref].model_copy(update={"route_mounts": route_mounts})


async def test_update_only_new_public_rows_need_acceptance() -> None:
    h = Harness()
    _preload_relay(
        h,
        paths=[{"path": "/status", "methods": ["GET"], "public": True}],
        route_mounts={"relay": "relay"},
    )
    new = _router_spec(
        paths=[
            {"path": "/status", "methods": ["GET"], "public": True},
            {"path": "/live", "methods": ["GET"], "public": True},
        ]
    )
    h.registry.resolved = make_resolved(new, version="2.0.0")
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    with pytest.raises(PublicRoutesNotAcceptedError) as exc:
        await inst.update("acme/relay")

    # Only the NEW public row is listed; the already-approved one is not re-asked.
    assert exc.value.public_routes == [{"item": "relay", "full_path": "/api/relay/live", "methods": ["GET"]}]


async def test_update_keeps_a_surviving_items_stored_base() -> None:
    h = Harness()
    _preload_relay(
        h,
        paths=[{"path": "/status", "methods": ["GET"], "public": False}],
        route_mounts={"relay": "channels/relay-2"},
    )
    new = _router_spec(paths=[{"path": "/status", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(new, version="2.0.0")
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    result = await inst.update("acme/relay")
    # No override given, so the surviving item keeps its stored (remapped) base.
    assert h.store.rows["acme/relay"].route_mounts == {"relay": "channels/relay-2"}
    assert result["routes"][0]["full_path"] == "/api/channels/relay-2/status"


async def test_update_excludes_own_installed_routes_from_collision() -> None:
    # The live registry still owns the OLD version's routes under this plugin's ref;
    # a surviving route must not self-collide.
    h = Harness()
    _preload_relay(
        h,
        paths=[{"path": "/status", "methods": ["GET"], "public": False}],
        route_mounts={"relay": "relay"},
    )
    new = _router_spec(paths=[{"path": "/status", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(new, version="2.0.0")
    owned = [_owned("/api/relay/status", ["GET"], label="plugin:acme/relay", ref="acme/relay")]
    inst = h.installer(owned_routes=lambda: owned, reserved_prefixes=_reserved)

    result = await inst.update("acme/relay")
    assert result["version"] == "2.0.0"


# -- preview -----------------------------------------------------------------


async def test_preview_fresh_install_reports_routes_and_public_rows() -> None:
    h = Harness()
    spec = _router_spec(
        paths=[
            {"path": "/status", "methods": ["GET"], "public": True},
            {"path": "/events", "methods": ["POST"], "public": False},
        ]
    )
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    out = await inst.preview("acme/relay", route_mounts={"relay": "channels/relay-2"})

    assert out["ref"] == "acme/relay"
    (item,) = out["items"]
    assert item["base"] == "channels/relay-2"
    assert item["default_base"] == "relay"
    assert {r["full_path"] for r in item["routes"]} == {
        "/api/channels/relay-2/status",
        "/api/channels/relay-2/events",
    }
    assert out["collisions"] == []
    assert out["public_routes"] == [{"item": "relay", "full_path": "/api/channels/relay-2/status", "methods": ["GET"]}]
    # A fresh install: every public row is new.
    assert out["new_public_routes"] == out["public_routes"]
    assert out["requires_public_acceptance"] is True
    # Preview makes NO state change.
    assert h.pip.calls == []
    assert h.store.record_calls == []


async def test_preview_reports_collisions_without_raising() -> None:
    h = Harness()
    spec = _router_spec(paths=[{"path": "/status", "methods": ["GET"], "public": False}])
    h.registry.resolved = make_resolved(spec)
    inst = h.installer(owned_routes=lambda: [_owned("/api/relay/status", ["GET"])], reserved_prefixes=_reserved)

    out = await inst.preview("acme/relay")
    assert out["collisions"][0]["conflict_owner"] == "core"


async def test_preview_names_a_public_route_under_a_reserved_prefix_beside_its_items() -> None:
    h = Harness()
    spec = _router_spec(
        base="auth",
        paths=[
            {"path": "/login", "methods": ["POST"], "public": True},
            {"path": "/users", "methods": ["GET"], "public": False},
        ],
    )
    h.registry.resolved = make_resolved(spec)
    owned = [_owned("/api/auth/login", ["POST"]), _owned("/api/auth/users", ["GET"])]
    inst = h.installer(owned_routes=lambda: owned, reserved_prefixes=_reserved)

    out = await inst.preview("acme/relay")

    assert [item["base"] for item in out["items"]] == ["auth"]
    # One row for each route: the public one's names the prefix, though a core route holds it too.
    assert out["collisions"] == [
        {
            "item": "relay",
            "full_path": "/api/auth/login",
            "methods": ["POST"],
            "conflict_owner": "reserved prefix",
            "conflict_path": "/api/auth",
        },
        {
            "item": "relay",
            "full_path": "/api/auth/users",
            "methods": ["GET"],
            "conflict_owner": "core",
            "conflict_path": "/api/auth/users",
        },
    ]
    moved = await inst.preview("acme/relay", route_mounts={"relay": "relay"})
    assert moved["collisions"] == []


async def test_preview_update_narrows_new_public_rows() -> None:
    h = Harness()
    _preload_relay(
        h,
        paths=[{"path": "/status", "methods": ["GET"], "public": True}],
        route_mounts={"relay": "relay"},
    )
    new = _router_spec(
        paths=[
            {"path": "/status", "methods": ["GET"], "public": True},
            {"path": "/live", "methods": ["GET"], "public": True},
        ]
    )
    h.registry.resolved = make_resolved(new, version="2.0.0")
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)

    out = await inst.preview("acme/relay")
    # Both are public, but only the new row is not already approved.
    assert len(out["public_routes"]) == 2
    assert out["new_public_routes"] == [{"item": "relay", "full_path": "/api/relay/live", "methods": ["GET"]}]
    assert out["requires_public_acceptance"] is True


def _installed_tool_row() -> dict[str, str]:
    return {"title": "by hand", "module": "pkg.new"}


def _no_pip() -> None:
    raise PipUnavailableError("no pip")


@pytest.mark.parametrize("installed", [False, True], ids=["install", "update"])
@pytest.mark.parametrize("refusal", ["entry", "pip", "plugins-dir", "connector"])
async def test_a_preview_refuses_what_its_operation_refuses(
    monkeypatch: pytest.MonkeyPatch, refusal: str, installed: bool
) -> None:
    h = Harness(manifest={"tools": [_installed_tool_row()]} if refusal == "entry" else None)
    if installed:
        h.store.preload(make_spec(version="1.0.0", provides=[tool_item("pkg.old")]), version="1.0.0")
    candidate = make_spec(version="2.0.0", provides=[tool_item("pkg.new")])
    if refusal == "connector":
        server = {**mcp_server_item(), "uses_connector": "absent"}
        candidate = make_spec(version="2.0.0", contract=None, provides=[server])
    h.registry.resolved = make_resolved(candidate, version="2.0.0", contract_range=candidate.contract)
    if refusal == "pip":
        monkeypatch.setattr(candidate_module, "ensure_pip_available", _no_pip)
    if refusal == "plugins-dir":
        h.plugins_dir = None
    expected = {
        "entry": ManifestCollisionError,
        "pip": PipUnavailableError,
        "plugins-dir": PluginsDirError,
        "connector": ConnectorDeclarationError,
    }[refusal]

    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)
    with pytest.raises(expected) as previewed:
        await inst.preview("tai42/toolbox", "2.0.0")
    with pytest.raises(expected) as operated:
        await (inst.update if installed else inst.install)("tai42/toolbox", "2.0.0")

    assert str(previewed.value) == str(operated.value)


async def test_an_update_preview_sets_the_plugin_s_own_entries_aside() -> None:
    h = Harness(manifest={"tools": [{"title": "pkg.same", "module": "pkg.same"}]})
    h.store.preload(make_spec(version="1.0.0", provides=[tool_item("pkg.same")]), version="1.0.0")
    h.registry.resolved = make_resolved(make_spec(version="2.0.0", provides=[tool_item("pkg.same")]), version="2.0.0")

    out = await h.installer(owned_routes=list, reserved_prefixes=_reserved).preview("tai42/toolbox")

    assert out["version"] == "2.0.0"
    assert h.cm._manifest == {"tools": [{"title": "pkg.same", "module": "pkg.same"}]}


@pytest.mark.parametrize(
    ("version", "package", "refusal"),
    [
        ("1.0.0", "tai42-toolbox", "already at 1.0.0"),
        ("2.0.0", None, "delivery form changed between versions"),
    ],
    ids=["same-version", "delivery-form"],
)
async def test_an_update_preview_refuses_the_installed_version_and_another_delivery_form(
    version: str, package: str | None, refusal: str
) -> None:
    h = Harness()
    h.store.preload(make_spec(version="1.0.0"), version="1.0.0")
    candidate = make_spec(version=version, package=package, contract=None, provides=[mcp_server_item()])
    h.registry.resolved = make_resolved(candidate, version=version, contract_range=None)

    with pytest.raises(InstallStateError, match=refusal):
        await h.installer(owned_routes=list, reserved_prefixes=_reserved).preview("tai42/toolbox", version)


# -- the reload mounts where the operator said --------------------------------


def _mounting_build(h: Harness, spec: PluginSpec, owned: list[OwnedRoute]) -> list[str]:
    """Make each write's build mount ``spec``'s routes as a rebuild does; returns the paths the last one served.

    A route-carrying item mounts at the base its stored row names, else at its declared one. A
    public route under a reserved prefix, a route another owner holds and two items on one path
    each refuse the build with nothing written, the paths served before it standing.
    """
    served: list[str] = []
    write = h.svc._write

    def _write(document: dict[str, Any]) -> PersistedChange:
        row = h.store.rows.get(spec.ref)
        mounts = resolve_mounts(spec, None, prior=None if row is None else row.route_mounts)
        mounted = resolved_routes(spec, mounts)
        refused: Exception | None = None
        if reserved_public_offenders(mounted, _reserved()):
            refused = MountMapError("a public route may not mount there")
        elif find_collisions(mounted, owned, exclude_ref=spec.ref):
            refused = CrossOwnerRouteCollisionError("one owner per route shape")
        if refused is not None:
            raise UnstartableConfigError(str(refused)) from refused
        persisted = write(document)
        served[:] = [route.full_path for route in mounted]
        return persisted

    h.svc._write = _write  # type: ignore[method-assign]
    return served


@pytest.mark.parametrize(
    ("base", "public"), [("taken", False), ("auth", True)], ids=["another-owner-s", "reserved-for-a-public-route"]
)
async def test_an_install_remapped_off_an_unusable_declared_base_lands(base: str, public: bool) -> None:
    h = Harness()
    spec = _router_spec(base=base, paths=[{"path": "/status", "methods": ["GET"], "public": public}])
    h.registry.resolved = make_resolved(spec)
    owned = [_owned("/api/taken/status", ["GET"])]
    served = _mounting_build(h, spec, owned)
    inst = h.installer(owned_routes=lambda: owned, reserved_prefixes=_reserved)

    result = await inst.install("acme/relay", route_mounts={"relay": "free"}, accept_public_routes=public)

    assert served == ["/api/free/status"]
    assert [route["full_path"] for route in result["routes"]] == served
    assert h.events.count("reload") == 1


async def test_an_update_whose_new_route_is_remapped_off_a_taken_base_lands() -> None:
    h = Harness()
    paths = [{"path": "/status", "methods": ["GET"], "public": False}]
    _preload_relay(h, paths=paths, route_mounts={"relay": "kept"})
    new = make_spec(
        namespace="acme",
        name="relay",
        package="acme-relay",
        version="2.0.0",
        provides=[
            router_item(paths=paths),
            router_item(name="extra", module="tai42_relay.extra", base="taken", paths=paths),
        ],
    )
    h.registry.resolved = make_resolved(new, version="2.0.0")
    owned = [_owned("/api/taken/status", ["GET"])]
    served = _mounting_build(h, new, owned)
    inst = h.installer(owned_routes=lambda: owned, reserved_prefixes=_reserved)

    result = await inst.update("acme/relay", route_mounts={"extra": "free"})

    assert served == ["/api/kept/status", "/api/free/status"]
    assert [route["full_path"] for route in result["routes"]] == served
    assert h.events.count("reload") == 1


@pytest.mark.parametrize("installed", [False, True], ids=["install", "update"])
async def test_a_remap_that_cannot_mount_is_refused_and_the_routes_served_before_stand(installed: bool) -> None:
    # The address is taken after the pre-flight read the routes: the operation fails whole, so no
    # receipt names an address the plugin is not served at.
    h = Harness()
    paths = [{"path": "/status", "methods": ["GET"], "public": False}]
    items = [
        router_item(paths=paths),
        router_item(name="extra", module="tai42_relay.extra", base="extra", paths=paths),
    ]

    def spec(version: str) -> PluginSpec:
        return make_spec(namespace="acme", name="relay", package="acme-relay", version=version, provides=items)

    served = _mounting_build(h, spec("2.0.0"), [_owned("/api/one/status", ["GET"])])
    inst = h.installer(owned_routes=list, reserved_prefixes=_reserved)
    if installed:
        h.registry.resolved = make_resolved(spec("1.0.0"), version="1.0.0")
        await inst.install("acme/relay", route_mounts={"relay": "kept"})
    h.registry.resolved = make_resolved(spec("2.0.0"), version="2.0.0")
    before = dict(h.store.rows)

    with pytest.raises(ManifestRefusedError, match="one owner per route shape"):
        await (inst.update if installed else inst.install)("acme/relay", route_mounts={"relay": "one"})

    assert h.store.rows == before
    if installed:
        assert served == ["/api/kept/status", "/api/extra/status"]
