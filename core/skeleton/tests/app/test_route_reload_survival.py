"""Plugin routes survive an in-process epoch rebuild.

An epoch rebuild re-imports each manifest module under its mount binding to re-fire
its ``@custom_route`` registrations into the fresh route table. A plugin whose routes
register in a SIBLING of its manifest leaf (the channel-plugin shape) drops every
route unless the reload pops+reimports that sibling too — and a distribution shipping
TWO route modules under distinct bindings (the accounts-postgres shape) must have each
re-fired under ITS OWN binding only, never blanket-reloaded. A leaf that registers a
route ITSELF and also imports a route-carrying sibling records BOTH modules, and a
rebuild must re-fire each exactly once so both routes survive. These drive the real
importer + mount-binding + route-registry seams the reload path uses.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.plugins import RouteDecl

from tai42_skeleton.app.importer import import_or_reload_package
from tai42_skeleton.app.mount_map import MountBinding, MountRegistrationError, bind_module
from tai42_skeleton.app.route_registry.metadata import RouteOwner
from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.marketplace.compat import CompatVerdict
from tai42_skeleton.marketplace.installed_packages import InstalledPackages

_PLUGIN_DIST_ROOT = Path(__file__).parent / "_fixtures" / "_plugin_dist"

# A no-distribution compat verdict: the fixture packages are on ``sys.path`` but not pip
# installed, so the role loops proceed with a logged note rather than a dist-backed range.
_UNKNOWN_VERDICT = CompatVerdict("unknown", "no dist")

# The sibling-route fixture (channel shape): the manifest leaf imports the sibling.
_SIBLING_LEAF = "route_sibling_plugin.register"
_SIBLING_MODULE = "route_sibling_plugin.inbound"
_SIBLING_OWNER = RouteOwner(kind="plugin", owner_ref="fixture/web", item_name="web")
_SIBLING_BINDING = MountBinding(
    owner_ref="fixture/web",
    item_name="web",
    base="channels/web",
    declared_routes=(RouteDecl(path="/inbound", methods=["POST"], public=True),),
)
_SIBLING_PATH = "/api/channels/web/inbound"

# The multi-router fixture (accounts-postgres shape): two leaves, two bindings.
_LOGIN_LEAF = "multi_router_plugin.routes_login"
_LOGIN_OWNER = RouteOwner(kind="plugin", owner_ref="fixture/accounts", item_name="login")
_LOGIN_BINDING = MountBinding(
    owner_ref="fixture/accounts",
    item_name="login",
    base="login",
    declared_routes=(RouteDecl(path="/session", methods=["POST"], public=True),),
)
_LOGIN_PATH = "/api/login/session"

_USERS_LEAF = "multi_router_plugin.routes_users"
_USERS_OWNER = RouteOwner(kind="plugin", owner_ref="fixture/accounts", item_name="users")
_USERS_BINDING = MountBinding(
    owner_ref="fixture/accounts",
    item_name="users",
    base="auth",
    declared_routes=(RouteDecl(path="/me", methods=["GET"], public=True),),
)
_USERS_PATH = "/api/auth/me"

# The dual-route fixture: the manifest leaf registers a route ITSELF and imports a
# route-carrying sibling, so the owner records BOTH modules under one binding.
_DUAL_LEAF = "dual_route_plugin.register"
_DUAL_SIBLING = "dual_route_plugin.inbound"
_DUAL_OWNER = RouteOwner(kind="plugin", owner_ref="fixture/dual", item_name="dual")
_DUAL_BINDING = MountBinding(
    owner_ref="fixture/dual",
    item_name="dual",
    base="dual",
    declared_routes=(
        RouteDecl(path="/status", methods=["GET"], public=True),
        RouteDecl(path="/inbound", methods=["POST"], public=True),
    ),
)
_DUAL_STATUS_PATH = "/api/dual/status"
_DUAL_INBOUND_PATH = "/api/dual/inbound"


def _forget(prefixes: tuple[str, ...]) -> None:
    for name in [n for n in sys.modules if any(n == p or n.startswith(f"{p}.") for p in prefixes)]:
        del sys.modules[name]


@pytest.fixture
def plugin_dist(monkeypatch: pytest.MonkeyPatch) -> Iterator[RouteRegistry]:
    """Put the fixture distributions on ``sys.path``, route their registrations into a
    FRESH registry (read indirectly by the probe), and forget the fixture modules and
    the probe before and after so each test imports them cleanly."""
    registry = RouteRegistry()
    monkeypatch.setattr("tai42_skeleton.app.route_registry.registry.route_registry", registry)
    monkeypatch.syspath_prepend(str(_PLUGIN_DIST_ROOT))
    prefixes = ("route_sibling_plugin", "multi_router_plugin", "dual_route_plugin", "_regprobe")
    _forget(prefixes)
    try:
        yield registry
    finally:
        _forget(prefixes)


def _reload_extra(registry: RouteRegistry, owner: RouteOwner, leaf: str) -> frozenset[str]:
    """The sibling module(s) the reload pops for ``owner`` — computed exactly as
    ``_route_sibling_modules`` does (the owner's recorded route modules, minus the
    leaf itself)."""
    return registry.owner_route_modules(owner) - {leaf}


def test_sibling_route_survives_a_leaf_reimport(plugin_dist: RouteRegistry) -> None:
    registry = plugin_dist

    # Boot: importing the leaf under its binding imports the sibling fresh, so the route
    # registers and the owner's route-registering module is remembered as the SIBLING.
    with bind_module(_SIBLING_BINDING):
        import_or_reload_package(_SIBLING_LEAF)
    assert registry.match(_SIBLING_PATH, "POST") is not None
    assert registry.owner_route_modules(_SIBLING_OWNER) == frozenset({_SIBLING_MODULE})

    # A leaf-only re-import leaves the sibling cached in sys.modules, so its registration
    # never re-fires: the declared route goes unregistered and the bind-time completeness
    # check must raise — the failure a rebuild that reimported the leaf alone would hit,
    # aborting boot rather than serving a route-dropping epoch.
    registry.reset_generation()
    with pytest.raises(MountRegistrationError, match="never registered"), bind_module(_SIBLING_BINDING):
        import_or_reload_package(_SIBLING_LEAF)

    # Popping the owner's recorded sibling too re-fires it under the SAME binding: the
    # declared route re-registers and the route is back in the table the rebuilt epoch
    # serves. Per-owner scoping keeps the reimport to exactly this sibling.
    registry.reset_generation()
    extra = _reload_extra(registry, _SIBLING_OWNER, _SIBLING_LEAF)
    assert extra == frozenset({_SIBLING_MODULE})
    with bind_module(_SIBLING_BINDING):
        import_or_reload_package(_SIBLING_LEAF, extra)
    assert registry.match(_SIBLING_PATH, "POST") is not None


def test_multi_router_distribution_reloads_each_module_under_its_own_binding(plugin_dist: RouteRegistry) -> None:
    import _regprobe  # pyright: ignore[reportMissingImports]  (on sys.path via the plugin_dist fixture)

    registry = plugin_dist

    # Boot: each leaf is its OWN route module, imported under its OWN binding.
    with bind_module(_LOGIN_BINDING):
        import_or_reload_package(_LOGIN_LEAF)
    with bind_module(_USERS_BINDING):
        import_or_reload_package(_USERS_LEAF)
    assert registry.match(_LOGIN_PATH, "POST") is not None
    assert registry.match(_USERS_PATH, "GET") is not None

    # A self-registering leaf records only ITSELF, so its reload widens to NOTHING —
    # the crux that keeps the two bindings from crossing.
    assert _reload_extra(registry, _LOGIN_OWNER, _LOGIN_LEAF) == frozenset()
    assert _reload_extra(registry, _USERS_OWNER, _USERS_LEAF) == frozenset()

    registry.reset_generation()
    _regprobe.exec_count.clear()

    # A full epoch rebuild re-imports EVERY manifest module — here both leaves, each
    # under ITS OWN binding.
    with bind_module(_LOGIN_BINDING):
        import_or_reload_package(_LOGIN_LEAF, _reload_extra(registry, _LOGIN_OWNER, _LOGIN_LEAF))
    with bind_module(_USERS_BINDING):
        import_or_reload_package(_USERS_LEAF, _reload_extra(registry, _USERS_OWNER, _USERS_LEAF))

    # Both routes re-fired at their CORRECT bases, and each module ran EXACTLY once — its
    # own reload — never dragged into the other's. Nothing ran bare or under the wrong
    # binding. Per-owner scoping forbids login's reload from ALSO popping+reimporting
    # users: a whole-distribution widen would re-run users a second time under login's
    # binding (recording /api/login/me) or bare (raising).
    assert registry.match(_LOGIN_PATH, "POST") is not None
    assert registry.match(_USERS_PATH, "GET") is not None
    assert registry.match("/api/login/me", "GET") is None
    assert _regprobe.exec_count[_LOGIN_LEAF] == 1
    assert _regprobe.exec_count[_USERS_LEAF] == 1


_EPS_OWNER = RouteOwner(kind="plugin", owner_ref="fixture/eps", item_name="eps")
_EPS_BINDING = MountBinding(
    owner_ref="fixture/eps",
    item_name="eps",
    base="eps",
    declared_routes=(RouteDecl(path="/inbound", methods=["POST"], public=True),),
)
_EPS_PATH = "/api/eps/inbound"

_EPS_INBOUND_SRC = """\
from _regprobe import register_route
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from tai42_skeleton.app.route_registry.metadata import RouteOwner

OWNER = RouteOwner(kind="plugin", owner_ref="fixture/eps", item_name="eps")


async def inbound(request: Request) -> Response:
    return JSONResponse({"data": {}})


register_route("/inbound", "POST", OWNER, inbound)
"""

# v2 leaf: the sibling is gone, so the leaf registers the route ITSELF.
_EPS_V2_LEAF_SRC = """\
from _regprobe import register_route
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from tai42_skeleton.app.route_registry.metadata import RouteOwner

OWNER = RouteOwner(kind="plugin", owner_ref="fixture/eps", item_name="eps")


async def inbound(request: Request) -> Response:
    return JSONResponse({"data": {}})


register_route("/inbound", "POST", OWNER, inbound)
"""


def test_update_that_deletes_the_sibling_reloads_cleanly(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # The epsilon-shaped plugin UPDATE: v1's manifest leaf registers by importing a
    # route-carrying SIBLING; v2's leaf self-registers and the update REMOVES the sibling
    # file. The reload's extra set — the owner's route modules recorded on the OLD epoch —
    # still names the vanished sibling, whose module is still cached in ``sys.modules``.
    # The reload must drop that extra against the filesystem (not its stale cached spec),
    # so the leaf reimport re-fires v2's own registration: the route stays live, boot
    # is not aborted by a ModuleNotFoundError, and the audit sees no drop.
    registry = RouteRegistry()
    monkeypatch.setattr("tai42_skeleton.app.route_registry.registry.route_registry", registry)
    monkeypatch.syspath_prepend(str(_PLUGIN_DIST_ROOT))  # for ``_regprobe``
    monkeypatch.syspath_prepend(str(tmp_path))

    pkg = tmp_path / "epsilon_plugin"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "register.py").write_text("import epsilon_plugin.inbound  # noqa: F401\n")
    (pkg / "inbound.py").write_text(_EPS_INBOUND_SRC)

    leaf = "epsilon_plugin.register"
    sibling = "epsilon_plugin.inbound"
    _forget(("epsilon_plugin",))
    try:
        # Boot v1: the leaf imports the sibling, which registers the route; the owner's
        # recorded route module is the SIBLING.
        with bind_module(_EPS_BINDING):
            import_or_reload_package(leaf)
        assert registry.match(_EPS_PATH, "POST") is not None
        assert registry.owner_route_modules(_EPS_OWNER) == frozenset({sibling})

        # The reload extra is computed from the OLD epoch — the vanished sibling.
        extra = _reload_extra(registry, _EPS_OWNER, leaf)
        assert extra == frozenset({sibling})

        # The update lands: the leaf self-registers and the sibling file is DELETED, while
        # its module stays cached in ``sys.modules`` from the boot import.
        (pkg / "register.py").write_text(_EPS_V2_LEAF_SRC)
        (pkg / "inbound.py").unlink()
        assert sibling in sys.modules

        # Reload under the binding with the stale extra: the sibling is dropped (its file is
        # gone), the leaf re-fires v2's own registration, and the route is back — no
        # ModuleNotFoundError, no ``MountRegistrationError`` boot-abort.
        registry.reset_generation()
        with bind_module(_EPS_BINDING):
            reloaded = import_or_reload_package(leaf, extra)
        assert reloaded == [leaf]
        assert sibling not in sys.modules
        assert registry.match(_EPS_PATH, "POST") is not None
        # The self-registering leaf now carries the route.
        assert leaf in registry.owner_route_modules(_EPS_OWNER)
    finally:
        _forget(("epsilon_plugin",))


def test_dual_route_leaf_and_sibling_both_survive_a_rebuild(plugin_dist: RouteRegistry) -> None:
    import _regprobe  # pyright: ignore[reportMissingImports]  (on sys.path via the plugin_dist fixture)

    registry = plugin_dist

    # Boot: the leaf registers its own route AND imports the sibling, so the owner
    # records BOTH modules and both routes serve.
    with bind_module(_DUAL_BINDING):
        import_or_reload_package(_DUAL_LEAF)
    assert registry.match(_DUAL_STATUS_PATH, "GET") is not None
    assert registry.match(_DUAL_INBOUND_PATH, "POST") is not None
    assert registry.owner_route_modules(_DUAL_OWNER) == frozenset({_DUAL_LEAF, _DUAL_SIBLING})

    # The reload extra is the sibling alone — the owner's route modules minus the leaf.
    extra = _reload_extra(registry, _DUAL_OWNER, _DUAL_LEAF)
    assert extra == frozenset({_DUAL_SIBLING})

    registry.reset_generation()
    _regprobe.exec_count.clear()

    # A rebuild pops+reimports the leaf and its sibling extra under the one binding: both
    # modules re-fire EXACTLY once and both routes are back in the table the epoch serves.
    with bind_module(_DUAL_BINDING):
        import_or_reload_package(_DUAL_LEAF, extra)
    assert registry.match(_DUAL_STATUS_PATH, "GET") is not None
    assert registry.match(_DUAL_INBOUND_PATH, "POST") is not None
    assert _regprobe.exec_count[_DUAL_LEAF] == 1
    assert _regprobe.exec_count[_DUAL_SIBLING] == 1


def test_channel_walk_under_a_bound_leaf_keeps_the_leaf_binding_for_its_sibling(plugin_dist: RouteRegistry) -> None:
    # The channel shape driven exactly as ``_import_manifest_module`` does — the caller binds
    # the manifest leaf, the importer imports: the route-carrying sibling keeps the leaf's
    # binding and registers the plugin's route.
    registry = plugin_dist
    with bind_module(_SIBLING_BINDING):
        import_or_reload_package(_SIBLING_LEAF)
    assert registry.match(_SIBLING_PATH, "POST") is not None
    assert registry.owner_route_modules(_SIBLING_OWNER) == frozenset({_SIBLING_MODULE})


_FOREIGN_ROUTES_LEAF = "foreign_role_plugin.routes"
_FOREIGN_OWNER = RouteOwner(kind="plugin", owner_ref="fixture/accounts", item_name="login")
_FOREIGN_ROUTES_BINDING = MountBinding(
    owner_ref="fixture/accounts",
    item_name="login",
    base="login",
    declared_routes=(RouteDecl(path="/session", methods=["POST"], public=True),),
)
_FOREIGN_ROUTES_PATH = "/api/login/session"

_NOTHING_INSTALLED = InstalledPackages(top_levels={}, editable_sources={}, distributions={})


def _run_import_pass(app: TaiMCP, entries: list[tuple[str, str]]) -> None:
    """Drive the import pass over ``(module, kind)`` rows: every compat refusal, then every drop, then each import."""
    for module, kind in entries:
        app._refuse_incompatible_manifest_module(module, kind, _NOTHING_INSTALLED)
    rows = [app._manifest_row(module, kind) for module, kind in entries]
    for row in rows:
        app._drop_manifest_module(row)
    for row in rows:
        app._import_manifest_module(row)


@pytest.fixture
def foreign_role_dist(monkeypatch: pytest.MonkeyPatch) -> Iterator[RouteRegistry]:
    """Put the foreign-role fixture distribution on ``sys.path``, route its ``custom_route``
    registrations into a FRESH registry, take every module as of no distribution, and forget
    its modules before and after."""
    registry = RouteRegistry()
    monkeypatch.setattr("tai42_skeleton.app.http.route_registry", registry)
    monkeypatch.setattr("tai42_skeleton.marketplace.compat.module_compat", lambda module, installed: _UNKNOWN_VERDICT)
    monkeypatch.syspath_prepend(str(_PLUGIN_DIST_ROOT))
    _forget(("foreign_role_plugin",))
    try:
        yield registry
    finally:
        _forget(("foreign_role_plugin",))


def test_a_package_walk_leaves_its_unmounted_router_item_module_out(foreign_role_dist: RouteRegistry) -> None:
    # The ROOT package under a non-route role, its router item mounted by no entry: the walk
    # imports the package and its ``provider`` and never imports ``routes``, whose
    # import-time ``mount_base()`` would raise with no binding — so nothing raises and the
    # route is not registered.
    registry = foreign_role_dist
    app = TaiMCP(name="foreign-role-unmounted")
    app._mount_map = {}

    with tai42_app.bound(app):
        _run_import_pass(app, [("foreign_role_plugin", "lifecycle")])

    assert sys.modules["foreign_role_plugin.provider"].REGISTERED is True
    assert _FOREIGN_ROUTES_LEAF not in sys.modules
    assert registry.match(_FOREIGN_ROUTES_PATH, "POST") is None


def test_a_mounted_router_item_module_imports_under_its_own_binding(foreign_role_dist: RouteRegistry) -> None:
    # The router role's own entry imports the router item's module under its binding: its
    # ``mount_base()`` captured at import resolves to its declared base and its route
    # registers under its own owner.
    registry = foreign_role_dist
    app = TaiMCP(name="foreign-role-mounted")
    app._mount_map = {_FOREIGN_ROUTES_LEAF: _FOREIGN_ROUTES_BINDING}

    with tai42_app.bound(app):
        _run_import_pass(app, [("foreign_role_plugin", "lifecycle"), (_FOREIGN_ROUTES_LEAF, "router")])

    assert sys.modules[_FOREIGN_ROUTES_LEAF].MOUNT_BASE == "/api/login"
    meta = registry.match(_FOREIGN_ROUTES_PATH, "POST")
    assert meta is not None
    assert meta.owner == _FOREIGN_OWNER
    assert meta.public is True


@pytest.mark.parametrize(
    ("router_entries", "expected_runs"),
    [
        ((_LOGIN_LEAF, _USERS_LEAF), {_LOGIN_LEAF: 1, _USERS_LEAF: 1}),
        ((_LOGIN_LEAF,), {_LOGIN_LEAF: 1, _USERS_LEAF: 0}),
    ],
    ids=["both-mounted", "users-unmounted"],
)
def test_accounts_shape_runs_each_mounted_route_module_once_per_pass(
    plugin_dist: RouteRegistry,
    monkeypatch: pytest.MonkeyPatch,
    router_entries: tuple[str, ...],
    expected_runs: dict[str, int],
) -> None:
    # The accounts-postgres shape through the real role loop: the ROOT package is a lifecycle
    # entry and its route modules are router entries. Each mounted route module's body runs
    # exactly once per pass, under its own binding; a route module no entry mounts runs zero
    # times and its route is absent. A second pass re-runs the same.
    import _regprobe  # pyright: ignore[reportMissingImports]  (on sys.path via the plugin_dist fixture)

    registry = plugin_dist
    monkeypatch.setattr("tai42_skeleton.marketplace.compat.module_compat", lambda module, installed: _UNKNOWN_VERDICT)
    app = TaiMCP(name="accounts-shape")
    bindings = {_LOGIN_LEAF: _LOGIN_BINDING, _USERS_LEAF: _USERS_BINDING}
    app._mount_map = {module: bindings[module] for module in router_entries}
    paths = {_LOGIN_LEAF: (_LOGIN_PATH, "POST"), _USERS_LEAF: (_USERS_PATH, "GET")}

    for _ in range(2):
        _regprobe.exec_count.clear()
        registry.reset_generation()
        _run_import_pass(
            app, [("multi_router_plugin", "lifecycle"), *((module, "router") for module in router_entries)]
        )
        assert {module: _regprobe.exec_count[module] for module in expected_runs} == expected_runs
        for module, runs in expected_runs.items():
            assert (registry.match(*paths[module]) is not None) is (runs == 1)


def test_an_import_pass_reads_the_distribution_map_once(
    plugin_dist: RouteRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pass takes one snapshot, and every module's compat verdict reads it: a multi-row pass
    # walks the installed distributions once, never once per row.
    from tai42_skeleton.marketplace import compat

    reads: list[None] = []

    def counted_distribution_map() -> InstalledPackages:
        reads.append(None)
        return _NOTHING_INSTALLED

    monkeypatch.setattr(compat, "distribution_map", counted_distribution_map)
    app = TaiMCP(name="snapshot-pass")
    installed = compat.distribution_map()
    for module, kind in [
        ("multi_router_plugin", "lifecycle"),
        (_LOGIN_LEAF, "router"),
        (_USERS_LEAF, "router"),
        (_SIBLING_LEAF, "channel"),
    ]:
        app._refuse_incompatible_manifest_module(module, kind, installed)
    assert len(reads) == 1
