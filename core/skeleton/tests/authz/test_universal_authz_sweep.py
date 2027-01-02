"""Universal-authz sweep — the core LIVE-stack security proof.

Boots the app through the real ``app.app_context`` harness with an ``api_tools``
manifest (no management tool modules loaded, projection enabled) that also wires
every dispatch-derivative the sweep must cover, then dispatches each modality
through the REAL ``McpToolEdgeMiddleware.on_call_tool`` installed on the booted
FastMCP surfaces — proving that, with access control ENABLED, a call with no
logged-in caller is DENIED and the denial surfaces as a ``ToolError`` specifically
backed by :class:`PermissionDeniedError` (never a generic error, never a silent
allow).

The submitted-tool decision — the request caller's decision the submit and
schedule-create doors take on a caller-supplied tool name — is swept over the same
tool names: insufficient scope denies, an owned key's attenuated scopes deny, a
sufficient identity and access control off allow.

The modalities (cases a-e):
  (a) a plain projected op dispatched via MCP (``remove_tool``);
  (a-priv) an INCLUDED tier-2 privileged op (``update_manifest``) — so the sweep
      is never vacuous (a real privileged op is on the surface);
  (b) a BACKEND-kind combo over a projected op (``remove_tool`` + ``backendswap``)
      — the execution-relocating case, proving the check fires caller-side BEFORE
      the extension/transform chain (before any backend enqueue), not worker-side;
  (c) an in-process combo over a projected op (``remove_tool`` + ``argswrap``);
  (d) a PRESET baked over a projected op (proving the name→base-op resolver
      consults ``PresetManager``, not just the extension-branch map);
  (e) the same projected op reachable through a SUB-MCP MOUNT (``/app/{slug}``),
      proving the sub-app's own edge decides it, not only the main server's.

For every modality the denial is asserted to be a ``ToolError`` caused SPECIFICALLY
by ``PermissionDeniedError``, and the tool's body is proven NOT
reached on a deny — mechanically enforcing "no projected tool is dispatchable
externally without a check, on any MCP surface, through any derivative".
"""

from __future__ import annotations

import asyncio
import pkgutil
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id

import tai42_skeleton.routers as _routers_pkg
from tai42_skeleton.access_control.request_scopes import (
    reset_request_effective_scopes,
    reset_request_identity_claims,
    set_request_effective_scopes,
    set_request_identity_claims,
)
from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.caller import authorize_caller_tool_call
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.tools.binding import door_call
from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

from .._fakes.access_control_gate import set_access_control
from .._fakes.mcp_call import edge_call
from .._fakes.projected_tools import ProjectedToolsRecorder
from .._fakes.sub_mcp_servers import build_sub_mcp_server
from ..access_control.conftest import (
    FakeAccessControlPg,
    FakeRedis,
    install_access_control_stores,
)

# Infra router modules carrying no projectable op; excluded so the stack loads only
# the operation-bearing routers (importing prometheus/metrics mutates process-global
# multiproc state that would leak into the metrics-CLI tests).
_INFRA_ROUTERS = frozenset(
    {
        "_tool_call",
        "health",
        "metrics",
        "metrics_settings",
        "observability_query",
        "observability_views",
        "prometheus",
        "tool_runs_settings",
    }
)


def _all_router_modules() -> list[str]:
    return [
        info.name
        for info in pkgutil.iter_modules(_routers_pkg.__path__, _routers_pkg.__name__ + ".")
        if info.name.rsplit(".", 1)[-1] not in _INFRA_ROUTERS
    ]


# Two routes carry the whole sweep: the plain/derivative ops all key on
# ``/api/tools/remove`` (``remove_tool`` and every derivative over it), and the
# included tier-2 op keys on ``/api/manifest/replace``. ``admin`` is the scope both
# guard. Both routes are FENCED, so the per-tag level pass admits only the admin
# discriminator: ``alice`` is an unowned condition-free ``"*"``, ``bob`` holds nothing.
def _seed_ac(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> FakeAccessControlPg:
    set_access_control(monkeypatch, enable=enable)
    pg = FakeAccessControlPg()
    redis = FakeRedis()
    pg.add_route("/api/tools/remove", "admin")
    pg.add_route("/api/manifest/replace", "admin")
    pg.add_policy("alice", scopes=["*"])
    pg.add_policy("bob", scopes=["other"])
    install_access_control_stores(monkeypatch, pg, redis)
    # The route index is process-global; rebuild it or an earlier boot's index un-fences a route.
    reset_route_index()
    return pg


def _sweep_manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "api_tools": {
                "enabled": True,
                # (a-priv) an included tier-2 privileged op, so a real privileged op
                # is on the surface to sweep — never vacuous.
                "include": ["update_manifest"],
                # (b) a BACKEND-kind combo and (c) an in-process combo, both over the
                # projected op ``remove_tool``.
                "extensions": {"remove_tool": [["backendswap"], ["argswrap"]]},
            },
            "extensions_modules": ["tests.app._fixtures.ext_kinds"],
            "routers_modules": _all_router_modules(),
            # "none" keeps the surface to exactly the operation-bearing routers
            # listed here (infra routers deliberately excluded), so the default core
            # set does not re-introduce the prometheus/metrics multiproc-state imports.
            "default_routers": "none",
        }
    )


class _Dispatcher:
    """Calls a tool name on ``server`` at its real ``McpToolEdgeMiddleware``, counting the bodies the call reaches,
    so a deny here is a deny BEFORE any enqueue."""

    def __init__(self, server: FastMCP) -> None:
        self._server = server
        self._edge = next(m for m in server.middleware if isinstance(m, McpToolEdgeMiddleware))

    async def assert_denied(self, name: str) -> None:
        """The dispatch raises the ``PermissionDeniedError``-backed ``ToolError``
        SPECIFICALLY and reaches no tool body (before any enqueue)."""
        with (
            patch.object(door_call, "in_process_body") as body,
            pytest.raises(ToolError) as excinfo,
        ):
            await edge_call(name, {}, edge=self._edge, server=self._server)
        assert isinstance(excinfo.value.__cause__, PermissionDeniedError), excinfo.value.__cause__
        assert body.call_count == 0, f"{name} reached its body on a deny"


def _main_dispatcher() -> _Dispatcher:
    return _Dispatcher(app._fast_mcp)


async def _decide(name: str) -> None:
    """The request caller's decision on ``name`` that the submit and schedule-create doors take."""
    await authorize_caller_tool_call(name, {}, tools=app.tools, preset_manager=app.preset_manager)


# The derivative tool names on the sweep stack.
_A_PLAIN = "remove_tool"
_A_PRIV = "update_manifest"  # tier-2, explicitly included
_B_BACKEND = "remove_tool_backendswap"  # BACKEND-kind combo branch
_C_INPROC = "remove_tool_argswrap"  # in-process (WRAPPER) combo branch
_SWEEP_PRESET = "authz_sweep_preset"  # preset baked over remove_tool
_MAIN_MODALITIES = [_A_PLAIN, _A_PRIV, _B_BACKEND, _C_INPROC, _SWEEP_PRESET]


async def _register_preset() -> None:
    """Bake a preset over the projected ``remove_tool`` so the resolver's
    ``PresetManager`` consultation is exercised (case d)."""
    await app.preset_manager.register(_SWEEP_PRESET, _A_PLAIN, {}, [], "")


@pytest.fixture(autouse=True)
def _tear_down_sweep_preset():
    """The process ``PresetManager`` outlives one ``app_context``, so the sweep
    preset would leak into the next test as a false name collision. Drop it after
    each test (store-free teardown)."""
    yield
    manager = app.preset_manager
    if manager.is_registered(_SWEEP_PRESET):
        asyncio.run(manager.remove(_SWEEP_PRESET))


# -- the sweep: DENY on every modality, ALLOW parity --------------------------


def test_authz_sweep_deny_without_identity_over_every_modality(monkeypatch: pytest.MonkeyPatch):
    """Access control ENABLED, no resolvable identity: every modality is DENIED
    with the ``PermissionDeniedError``-backed ``ToolError`` before the tool's body."""
    _seed_ac(monkeypatch, enable=True)

    async def run():
        async with app.app_context(_sweep_manifest()):
            await _register_preset()
            d = _main_dispatcher()
            # (a) plain, (a-priv) included tier-2, (b) backend combo, (c) in-process
            # combo, (d) preset — all denied on the MAIN MCP edge.
            for name in _MAIN_MODALITIES:
                await d.assert_denied(name)

    asyncio.run(run())


def _default_projected_names() -> list[str]:
    """Every DEFAULT-projected operation name, taken from the REAL projection over the
    live registry — so this exhaustive sweep can never silently drift from what
    actually projects (a new leaf op joins the sweep the moment it projects)."""
    from tai42_contract.manifest import ApiToolsConfig

    from tai42_skeleton.operations.projection import project_operations
    from tai42_skeleton.operations.registry import operation_registry

    return project_operations(
        SimpleNamespace(tools=ProjectedToolsRecorder()), ApiToolsConfig(enabled=True), registry=operation_registry
    )


def test_authz_sweep_deny_covers_every_default_projected_op(monkeypatch: pytest.MonkeyPatch):
    """Exhaustive fail-safe: EVERY default-projected op — not just a
    representative — is DENIED on the plain-op modality (AC enabled, no identity) at
    the REAL MCP edge. This is the mechanical proof that no projected
    tool is dispatchable without a check; a router/sub-mcp/preset gap fails HERE, not
    in production. Cheap: caller-side only, no backend."""
    _seed_ac(monkeypatch, enable=True)

    async def run():
        async with app.app_context(_sweep_manifest()):
            projected = _default_projected_names()
            assert projected, "no operations projected — the sweep would be vacuous"
            d = _main_dispatcher()
            swept = 0
            for name in projected:
                await d.assert_denied(name)
                swept += 1
            # Non-vacuous: every projected op was swept, none skipped.
            assert swept == len(projected)

    asyncio.run(run())


def test_submitted_tool_decision_denies_insufficient_scope_for_every_derivative(monkeypatch: pytest.MonkeyPatch):
    """A resolvable caller whose scope does NOT cover the op's resource is denied
    (insufficient scope) by the submitted-tool decision, for the plain op and every
    derivative over it."""
    _seed_ac(monkeypatch, enable=True)

    async def run():
        async with app.app_context(_sweep_manifest()):
            await _register_preset()
            tok = set_request_user_id("bob")  # bob holds no scopes
            try:
                for name in _MAIN_MODALITIES:
                    with pytest.raises(PermissionDeniedError, match="insufficient scope"):
                        await _decide(name)
            finally:
                reset_request_user_id(tok)

    asyncio.run(run())


def test_submitted_tool_decision_allows_sufficient_identity_for_every_derivative(monkeypatch: pytest.MonkeyPatch):
    """ALLOW parity: a caller the whole submitted-tool decision admits (the swept ops are
    fenced, so that is the admin discriminator) is allowed for the plain op and every
    derivative over it."""
    _seed_ac(monkeypatch, enable=True)

    async def run():
        async with app.app_context(_sweep_manifest()):
            await _register_preset()
            tok = set_request_user_id("alice")  # alice is the admin discriminator
            try:
                for name in _MAIN_MODALITIES:
                    await _decide(name)
            finally:
                reset_request_user_id(tok)

    asyncio.run(run())


def test_authz_sweep_allow_when_access_control_disabled(monkeypatch: pytest.MonkeyPatch):
    """With access control off the submitted-tool decision allows everything — the
    deny-on-no-identity rule applies only when access control is enabled."""
    _seed_ac(monkeypatch, enable=False)

    async def run():
        async with app.app_context(_sweep_manifest()):
            await _register_preset()
            # No identity bound, yet every modality is allowed.
            for name in _MAIN_MODALITIES:
                await _decide(name)

    asyncio.run(run())


# -- case (e): the sub-MCP mount ----------------------------------------------


def test_authz_sweep_sub_mcp_mount_deny(monkeypatch: pytest.MonkeyPatch, built_sub_mcp_servers: list[Any]):
    """Case (e): the projected op reached through a SUB-MCP mount is denied without
    identity by the edge installed on the SUB-app's own FastMCP. Proves the main
    server's edge is not the only guard (a missing sub-app edge would let this through)."""
    _seed_ac(monkeypatch, enable=True)

    async def run():
        async with app.app_context(_sweep_manifest()):
            await build_sub_mcp_server("authzsweep", [_A_PLAIN])

            assert built_sub_mcp_servers, "no sub-MCP FastMCP was built"
            [mount] = built_sub_mcp_servers

            # Deny without identity — the SUB-app's edge decides.
            await _Dispatcher(mount).assert_denied(_A_PLAIN)

    asyncio.run(run())


# -- owned-key OWNER-attenuation parity on the submitted-tool decision ---------


def test_owned_key_attenuation_holds_on_the_submitted_tool_decision(monkeypatch: pytest.MonkeyPatch):
    """The submitted-tool decision consumes the HTTP edge's owner-attenuated effective
    scopes (bound as a pair with the caller id), so an owned/delegated key attenuated
    BELOW an op's requirement is denied even though its OWN policy scopes would allow
    it — a submitted or scheduled tool never out-permits HTTP.

    On a FENCED op the fence keys on the CALLER, not the owner: an admin cannot delegate
    fence access by minting a broad owned key. The two legs therefore deny for two distinct
    reasons — insufficient scope, then the hard fence."""
    pg = _seed_ac(monkeypatch, enable=True)
    # A delegated key whose OWN policy scopes include "admin", but whose
    # owner-attenuated effective scopes do NOT. Its owner is the admin discriminator, yet
    # the swept ops are FENCED, so it never clears the fence.
    pg.add_policy("delegated", scopes=["admin"], policy_data={OWNER_USER_ID_CLAIM: "alice"})

    async def run():
        async with app.app_context(_sweep_manifest()):
            # The guard binds id, effective scopes and verified claims as one set.
            tok_id = set_request_user_id("delegated")
            tok_cl = set_request_identity_claims({OWNER_USER_ID_CLAIM: "alice"})
            # Attenuated below the requirement: the guard bound effective_scopes
            # that EXCLUDE "admin" (owner ∩ key). The scope term denies first.
            tok_sc = set_request_effective_scopes(("read",))
            try:
                with pytest.raises(PermissionDeniedError, match="insufficient scope"):
                    await _decide(_A_PLAIN)
            finally:
                reset_request_effective_scopes(tok_sc)

            # Scope-sufficient: the scope term passes, but an owned key is never the admin
            # principal, so the hard fence denies.
            tok_sc = set_request_effective_scopes(("admin",))
            try:
                with pytest.raises(PermissionDeniedError, match="is not permitted"):
                    await _decide(_A_PLAIN)
            finally:
                reset_request_effective_scopes(tok_sc)
                reset_request_identity_claims(tok_cl)
                reset_request_user_id(tok_id)

    asyncio.run(run())
