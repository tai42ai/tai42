"""The boot/reload mount map: binding sources, the reserved-prefix boot-fail, the
import-time contextvar, and the declared-but-unregistered completeness check."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from tai42_contract.plugins import (
    PluginItem,
    PluginItemKind,
    PluginSpec,
    RouteDecl,
    RoutesDecl,
)

from tai42_skeleton.app.mount_map import (
    MountBinding,
    MountMapError,
    MountRegistrationError,
    _reject_reserved_public_routes,
    bind_module,
    build_mount_map,
    current_mount_binding,
    note_registered,
    packaged_spec_for_module,
    route_item_modules,
)

from .._fakes.async_returning import async_returning
from ..db import _hook_editable

_RESERVED = ("/api/auth",)

_PLUGIN_DIST_ROOT = Path(__file__).parent / "_fixtures" / "_plugin_dist"


async def _no_overrides() -> dict[str, dict[str, str]]:
    """An override loader with no persisted route mounts."""
    return {}


def _router_spec(
    *,
    namespace: str = "acme",
    name: str = "one",
    module: str = "acme_one.router",
    item_name: str = "web",
    base: str = "acme/one",
    path: str = "/ping",
    public: bool = True,
) -> PluginSpec:
    return PluginSpec(
        spec_version=1,
        namespace=namespace,
        name=name,
        package=f"{namespace}-{name}",
        version="1.0.0",
        description="a router plugin",
        license="MIT",
        contract=">=2,<3",
        categories=["utilities"],
        provides=[
            PluginItem(
                kind=PluginItemKind.ROUTER,
                name=item_name,
                module=module,
                description="the router item",
                routes=RoutesDecl(base=base, paths=[RouteDecl(path=path, methods=["GET"], public=public)]),
            )
        ],
    )


def _channel_no_routes_spec(module: str = "acme_chan.channel") -> PluginSpec:
    return PluginSpec(
        spec_version=1,
        namespace="acme",
        name="chan",
        package="acme-chan",
        version="1.0.0",
        description="a channel with no routes",
        license="MIT",
        contract=">=2,<3",
        categories=["utilities"],
        provides=[
            PluginItem(
                kind=PluginItemKind.CHANNEL,
                name="relay",
                module=module,
                description="a route-less channel",
            )
        ],
    )


def _packaged(specs: dict[str, PluginSpec], monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the packaged-spec lookup: module → its PluginSpec, else None."""
    monkeypatch.setattr(
        "tai42_skeleton.app.mount_map.packaged_spec_for_module",
        lambda module: specs.get(module),
    )


async def test_packaged_binding_uses_declaration_base_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _router_spec()
    _packaged({"acme_one.router": spec}, monkeypatch)
    mapping = await build_mount_map(["acme_one.router"], _RESERVED, _no_overrides)
    binding = mapping["acme_one.router"]
    assert binding.owner_ref == "acme/one"
    assert binding.item_name == "web"
    assert binding.base == "acme/one"
    assert binding.resolved_path("/ping") == "/api/acme/one/ping"


async def test_route_mounts_override_the_base(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _router_spec()
    _packaged({"acme_one.router": spec}, monkeypatch)
    mapping = await build_mount_map(
        ["acme_one.router"], _RESERVED, async_returning({"acme/one": {"web": "relays/web"}})
    )
    binding = mapping["acme_one.router"]
    assert binding.base == "relays/web"
    assert binding.resolved_path("/ping") == "/api/relays/web/ping"


def _spec_of(*items: PluginItem) -> PluginSpec:
    return _router_spec().model_copy(update={"provides": list(items)})


def _tool_item(module: str) -> PluginItem:
    return PluginItem(kind=PluginItemKind.TOOL, name="probe", module=module, description="a tool")


async def test_a_route_less_item_gets_no_binding_and_reads_no_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _packaged(
        {
            "acme_chan.channel": _channel_no_routes_spec(),
            "acme_one.tools": _spec_of(_tool_item("acme_one.tools")),
        },
        monkeypatch,
    )

    async def _fail() -> dict:
        raise AssertionError("the override loader must not be called when no item declares routes")

    mapping = await build_mount_map(["acme_chan.channel", "acme_one.tools"], _RESERVED, _fail)

    assert mapping == {}


async def test_a_module_a_tool_and_a_router_item_share_binds_the_declared_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router_spec(module="acme_one.shared").provides[0]
    _packaged({"acme_one.shared": _spec_of(_tool_item("acme_one.shared"), router)}, monkeypatch)

    binding = (await build_mount_map(["acme_one.shared"], _RESERVED, _no_overrides))["acme_one.shared"]

    assert binding.item_name == "web"


async def test_the_spec_of_a_package_is_read_once_for_all_its_modules() -> None:
    modules = ["acme_one.first", "acme_one.second", "acme_one.helpers", "operator_module", "operator_module.more"]
    read: list[str] = []

    def _read(module: str) -> PluginSpec | None:
        read.append(module)
        if module.startswith("operator_module"):
            return None
        return _spec_of(
            _tool_item("acme_one.first"), _tool_item("acme_one.second").model_copy(update={"name": "second"})
        )

    mapping = await build_mount_map(modules, _RESERVED, _no_overrides, read_spec=_read)

    assert read == ["acme_one.first", "operator_module"]
    assert mapping == {}


async def test_a_module_no_item_names_gets_no_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    _packaged({"acme_one.helpers": _router_spec()}, monkeypatch)
    assert await build_mount_map(["acme_one.helpers"], _RESERVED, _no_overrides) == {}


async def test_operator_module_with_no_packaged_spec_gets_no_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    # A manifest module whose top-level package ships no tai-plugin.yml (an
    # operator-authored deployment module) keeps core semantics: no binding.
    _packaged({}, monkeypatch)
    mapping = await build_mount_map(["some.operator.module"], _RESERVED, _no_overrides)
    assert mapping == {}


async def test_overrides_are_not_read_when_no_plugin_route_module_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    # No packaged plugin route module → the override loader is never invoked (no
    # install-store round-trip on a deployment with none).
    _packaged({}, monkeypatch)

    async def _fail() -> dict:
        raise AssertionError("the override loader must not be called with no plugin route module")

    assert await build_mount_map(["some.operator.module"], _RESERVED, _fail) == {}


async def test_public_route_under_reserved_prefix_fails_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _router_spec(base="auth", path="/keys", public=True)
    _packaged({"acme_one.router": spec}, monkeypatch)
    with pytest.raises(MountMapError):
        await build_mount_map(["acme_one.router"], _RESERVED, _no_overrides)


def test_reserved_prefix_audit_canonicalizes_the_resolved_path() -> None:
    # Defense-in-depth: a non-canonical base ("x/../auth") whose RAW resolved path is
    # /api/x/../auth/keys falls under the reserved /api/auth ONLY after dot-resolution.
    # The audit canonicalizes before comparing, so "reserved always wins" holds even
    # for a non-canonical form the contract's segment validation would not itself
    # produce. A raw startswith comparison would let it through.
    binding = MountBinding(
        owner_ref="acme/one",
        item_name="web",
        base="x/../auth",
        declared_routes=(RouteDecl(path="/keys", methods=["GET"], public=True),),
    )
    with pytest.raises(MountMapError):
        _reject_reserved_public_routes({"acme_one.router": binding}, _RESERVED)


def test_reserved_prefix_audit_leaves_a_canonical_offside_route_alone() -> None:
    # A public route whose canonical resolved path is NOT under the reserved prefix is
    # untouched — the canonicalization narrows, it does not over-reject. base "things/.."
    # resolves /api/things/../keys -> /api/keys, which is not under /api/auth.
    binding = MountBinding(
        owner_ref="acme/one",
        item_name="web",
        base="things/..",
        declared_routes=(RouteDecl(path="/keys", methods=["GET"], public=True),),
    )
    _reject_reserved_public_routes({"acme_one.router": binding}, _RESERVED)


async def test_authed_route_under_reserved_prefix_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    # A NON-public route under the reserved prefix is legitimate (the auth surface).
    spec = _router_spec(base="auth", path="/users", public=False)
    _packaged({"acme_one.router": spec}, monkeypatch)
    mapping = await build_mount_map(["acme_one.router"], _RESERVED, _no_overrides)
    assert mapping["acme_one.router"].base == "auth"


def test_find_route_matches_exact_path_and_method_set() -> None:
    binding = MountBinding(
        owner_ref="acme/one",
        item_name="web",
        base="acme/one",
        declared_routes=(RouteDecl(path="/ping", methods=["GET"], public=True),),
    )
    assert binding.find_route("/ping", frozenset({"GET"})) is not None
    assert binding.find_route("/ping", frozenset({"POST"})) is None
    assert binding.find_route("/pong", frozenset({"GET"})) is None


def test_bind_module_carries_the_binding_on_the_contextvar() -> None:
    binding = MountBinding("acme/one", "web", "acme/one", (RouteDecl(path="/ping", methods=["GET"], public=True),))
    assert current_mount_binding() is None
    with bind_module(binding):
        assert current_mount_binding() is binding
        note_registered("/ping", frozenset({"GET"}))
    assert current_mount_binding() is None


def test_declared_but_unregistered_route_raises_on_clean_import() -> None:
    binding = MountBinding(
        "acme/one",
        "web",
        "acme/one",
        (
            RouteDecl(path="/ping", methods=["GET"], public=True),
            RouteDecl(path="/pong", methods=["POST"], public=True),
        ),
    )
    with pytest.raises(MountRegistrationError, match="never registered"), bind_module(binding):
        note_registered("/ping", frozenset({"GET"}))


def test_bind_module_none_is_a_passthrough() -> None:
    with bind_module(None):
        assert current_mount_binding() is None


def test_reading_a_packaged_spec_imports_no_plugin_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(_PLUGIN_DIST_ROOT))
    monkeypatch.delitem(sys.modules, "foreign_role_plugin", raising=False)

    spec = packaged_spec_for_module("foreign_role_plugin.provider")

    assert spec is not None
    assert spec.ref == "fixture/accounts"
    assert "foreign_role_plugin" not in sys.modules


def test_a_spec_only_the_packages_loader_serves_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install = _hook_editable.lay_out(tmp_path, "meson", spec_text=_hook_editable.spec_yaml())
    _hook_editable.activate(monkeypatch, install)
    try:
        spec = packaged_spec_for_module(_hook_editable.TOOLS_MODULE)
        assert spec is not None
        assert spec.ref == "tai42/hookprobe"
        assert _hook_editable.TOP_LEVEL not in sys.modules
    finally:
        _hook_editable.forget_modules()


def test_route_item_modules_are_the_router_and_channel_items_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(_PLUGIN_DIST_ROOT))
    assert route_item_modules("foreign_role_plugin") == frozenset({"foreign_role_plugin.routes"})
    assert route_item_modules("tests.app._fixtures.neutral") == frozenset()
