"""``authz.check``: the AC-disabled/internal/no-identity gates, path synthesis,
the scope + jq-fence decision, and HTTP↔MCP parity for the same operation."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import re
from typing import cast
from urllib.parse import quote

import pytest
from fastmcp.server.auth import AccessToken
from starlette.responses import Response
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.template import TemplateBodyError
from tai42_kit.doors import register_door
from tai42_kit.settings import reset_all_settings
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.access_control import role_grants as role_grants_module
from tai42_skeleton.access_control.adapter import handle_auth_error
from tai42_skeleton.access_control.backend import AccessControlAuthBackend
from tai42_skeleton.access_control.decision import AccessDecisionMiddleware
from tai42_skeleton.access_control.middleware import ResourceGuardMiddleware
from tai42_skeleton.access_control.path_canon import canonicalize_path, request_canonical_path
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.role_gate import reset_route_index, resolve_route_meta
from tai42_skeleton.access_control.role_surface import grantable_feature_tags
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.verifier import AccessControlVerifier, is_always_public_prefix
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.scan import load_all_routes
from tai42_skeleton.authz.check import check, synthesize_path
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL, CallerIdentity, resolve_caller_identity
from tai42_skeleton.operations.decorator import operation, operation_metadata_of
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.template import NoStorageProviderError

from .._fakes.access_control_gate import set_access_control
from ..access_control.conftest import FakeRedis, install_access_control_stores
from .conftest import FENCED_TEMPLATE_ROUTE, PROBE_ROUTES, SHADOW_ROUTE


def _op(reg, route="/api/things/wipe", method="POST"):
    @operation(name="wipe", summary="Wipe", tags=["things"], registry=reg)
    async def wipe(**_):
        return {}

    meta = operation_metadata_of(wipe)
    meta.route_template = route
    meta.http_method = method
    return meta


# -- path synthesis ----------------------------------------------------------


def test_synthesize_path_substitutes_path_args():
    reg = OperationRegistry()
    meta = _op(reg, route="/api/mcp-status/{title}/deregister")
    assert synthesize_path(meta, {"title": "srv"}) == "/api/mcp-status/srv/deregister"


def test_a_slashed_record_key_synthesizes_and_pins_the_record_route():
    # The tool-edge counterpart of the HTTP record fix: a thread ``{key}`` carries ``/``,
    # so the op door synthesizes it as ONE encoded segment (the SAME canonical form the
    # raw-path HTTP door reasons on) and pins it to the real, raw-path-matched record route
    # — never denied for "spanning more than one segment", never mis-resolved.
    from tai42_skeleton.authz.check import _own_route

    reset_route_index()
    reg = OperationRegistry()
    record_template = "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"
    meta = _op(reg, route=record_template, method="GET")
    path = synthesize_path(
        meta,
        {"name": "s", "target_kind": "agent", "target_name": "a-42", "kind": "thread", "key": "bridge:web:acme/u-42"},
    )
    assert path == "/api/states/s/records/agent/a-42/thread/bridge:web:acme%2Fu-42"
    route = _own_route(meta, path, "GET")
    assert route.name == "read_state_record"
    assert route.raw_path_matched is True


def test_a_slashed_entry_title_synthesizes_and_pins_its_door():
    from tai42_skeleton.authz.check import _own_route

    reset_route_index()
    meta = _op(OperationRegistry(), route="/api/mcp-config/entries/{title}", method="DELETE")
    path = synthesize_path(meta, {"title": "io.github.acme/search"})
    assert path == "/api/mcp-config/entries/io.github.acme%2Fsearch"
    assert _own_route(meta, path, "DELETE").name == "remove_mcp_entry"


def test_synthesize_path_preserves_slash_in_path_converter_value():
    reg = OperationRegistry()
    meta = _op(reg, route="/api/resources/{resource_id:path}")
    assert synthesize_path(meta, {"resource_id": "a/b/c"}) == "/api/resources/a/b/c"


def test_synthesize_path_missing_arg_denies():
    reg = OperationRegistry()
    meta = _op(reg, route="/api/x/{id}")
    with pytest.raises(PermissionDeniedError):
        synthesize_path(meta, {})


def test_synthesize_path_encodes_a_data_slash_into_one_segment():
    # A plain ``{name}`` names ONE segment; a ``/`` in its value is DATA (a thread key
    # carries ``/``), re-encoded to ``%2F`` so it stays inside the segment — the SAME
    # canonical form the HTTP edge derives from the raw request target. The fail-closed
    # resolve then denies it for a non-raw route (covered by the fenced-operation test).
    reg = OperationRegistry()
    meta = _op(reg, route="/api/x/{id}")
    assert synthesize_path(meta, {"id": "a/b"}) == "/api/x/a%2Fb"
    # A double-encoded slash (a principal that itself carried ``/``) stays distinct.
    assert synthesize_path(meta, {"id": "a%2Fb"}) == "/api/x/a%252Fb"


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_synthesize_path_refuses_an_empty_or_dot_segment(value):
    # Empty collapses the segment out of the path; a dot segment re-parents it.
    reg = OperationRegistry()
    meta = _op(reg, route="/api/x/{id}")
    with pytest.raises(PermissionDeniedError, match="is not a path segment"):
        synthesize_path(meta, {"id": value})


@pytest.mark.parametrize("value", ["../escape", "a/../b", "a/./b", "a//b", ""])
def test_synthesize_path_refuses_a_dot_segment_in_a_path_converter_value(value):
    # A ``:path`` value may span segments, but a dot or empty segment inside it still
    # re-parents or collapses the path.
    reg = OperationRegistry()
    meta = _op(reg, route="/api/resources/{resource_id:path}")
    with pytest.raises(PermissionDeniedError, match="is not a path segment"):
        synthesize_path(meta, {"resource_id": value})


_RECORD_TEMPLATE = "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"
_RESOURCE_TEMPLATE = "/api/storage/entries/{resource_id:path}"


@pytest.mark.parametrize(
    "key", ["https://site.example/a?b=1", "https://site.example/a/", "a/../b", "50%2Foff", "%2E%2E"]
)
def test_a_record_key_is_judged_at_the_path_its_route_serves(key):
    from tai42_skeleton.authz.check import _own_route

    reset_route_index()
    meta = _op(OperationRegistry(), route=_RECORD_TEMPLATE, method="GET")
    path = synthesize_path(
        meta, {"name": "s", "target_kind": "agent", "target_name": "a", "kind": "thread", "key": key}
    )
    sent = f"/api/states/s/records/agent/a/thread/{quote(key, safe='')}"
    assert path == request_canonical_path({"raw_path": sent.encode("ascii"), "path": sent})
    assert _own_route(meta, path, "GET").name == "read_state_record"


@pytest.mark.parametrize("name", ["docs/50%25.txt", "docs/a%2Fb.txt", "docs/%2E%2E/x", "docs/100%"])
def test_a_file_name_with_a_percent_code_is_judged_at_the_path_its_route_serves(name):
    meta = _op(OperationRegistry(), route=_RESOURCE_TEMPLATE, method="GET")
    path = synthesize_path(meta, {"resource_id": name})
    sent = f"/api/storage/entries/{quote(name, safe='/')}"
    assert path == request_canonical_path({"raw_path": sent.encode("ascii"), "path": sent})
    # The decision re-reads the path in its canonical form and must find the same one.
    assert canonicalize_path(path) == path


# -- the gates ---------------------------------------------------------------


def test_access_control_disabled_allows_everything():
    reg = OperationRegistry()
    meta = _op(reg)
    settings = AccessControlSettings(enable=False)
    asyncio.run(check(CallerIdentity(user_id=None), meta, {}, settings=settings))  # no raise


def test_internal_principal_allowed():
    reg = OperationRegistry()
    meta = _op(reg)
    asyncio.run(check(INTERNAL_PRINCIPAL, meta, {}, settings=AccessControlSettings()))  # no raise


def test_external_no_identity_denied(monkeypatch):
    set_access_control(monkeypatch, enable=True)
    reg = OperationRegistry()
    meta = _op(reg)
    with pytest.raises(PermissionDeniedError, match="no caller identity"):
        asyncio.run(check(CallerIdentity(user_id=None), meta, {}, settings=AccessControlSettings()))


def test_registered_op_with_no_row_resolves_universal_scope(ac_env, bound_app):
    # A registered operation the operator mapped to NO route row resolves to the universal
    # scope at the tool edge, exactly as it does at the HTTP door: a wildcard-holder (any
    # seeded role) is admitted, and a non-wildcard caller is denied for INSUFFICIENT SCOPE
    # (not "route not configured" — the operation's route IS served, it is simply unmapped).
    reg = OperationRegistry()
    meta = _op(reg)  # /api/things/wipe is a registered route; no pg row
    ac_env.add_policy("root", scopes=["*"])
    ac_env.add_policy("alice", scopes=["things"])
    asyncio.run(check(CallerIdentity(user_id="root"), meta, {}, settings=AccessControlSettings()))  # no raise
    with pytest.raises(PermissionDeniedError, match="insufficient scope"):
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=AccessControlSettings()))


def test_public_route_allowed(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", settings.public_resource_id)
    ac_env.add_policy("alice", scopes=["other"])
    reg = OperationRegistry()
    meta = _op(reg)
    asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))  # no raise


def test_scoped_caller_allowed_unscoped_denied(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("alice", scopes=["things"])
    ac_env.add_policy("bob", scopes=["other"])
    reg = OperationRegistry()
    meta = _op(reg)

    asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))
    with pytest.raises(PermissionDeniedError, match="insufficient scope"):
        asyncio.run(check(CallerIdentity(user_id="bob"), meta, {}, settings=settings))


def test_wildcard_scope_allowed(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("root", scopes=["*"])
    reg = OperationRegistry()
    meta = _op(reg)
    asyncio.run(check(CallerIdentity(user_id="root"), meta, {}, settings=settings))


def test_disabled_principal_denied(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("alice", scopes=["things"], policy_data={"disabled": True})
    reg = OperationRegistry()
    meta = _op(reg)
    with pytest.raises(PermissionDeniedError, match="disabled"):
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))


def test_jq_fence_denies_over_synthesized_path(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    # A fence that only allows GET; a POST synthesized path is rejected.
    ac_env.add_policy("alice", scopes=["things"], condition={"content": '.request.method == "GET"'})
    reg = OperationRegistry()
    meta = _op(reg, method="POST")
    with pytest.raises(PermissionDeniedError, match="policy condition rejected"):
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))


def test_jq_fence_allows_matching_path(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("alice", scopes=["things"], condition={"content": '.request.path == "/api/things/wipe"'})
    reg = OperationRegistry()
    meta = _op(reg, method="POST")
    asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))


def test_synthesize_path_without_route_template_raises():
    reg = OperationRegistry()
    meta = _op(reg)
    meta.route_template = None
    with pytest.raises(ValueError, match="no route template"):
        synthesize_path(meta, {})


def test_route_resolution_failure_denies_fail_closed(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.fault = ("SELECT scope_id FROM access_control_routes WHERE url", RuntimeError("redis down"))
    reg = OperationRegistry()
    meta = _op(reg)
    with pytest.raises(PermissionDeniedError, match="access denied"):
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))


def test_every_route_row_of_one_pattern_counts_at_the_tool_edge(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/things-a", "things", pattern=r"^/api/things/wipe$")
    ac_env.add_route("/things-b", settings.public_resource_id, pattern=r"^/api/things/wipe$")
    ac_env.add_route("/elsewhere", "other")
    ac_env.add_policy("alice", scopes=["other"])
    ac_env.add_policy("bob", scopes=["things"])
    meta = _op(OperationRegistry())
    with pytest.raises(PermissionDeniedError, match="access denied"):
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))
    asyncio.run(check(CallerIdentity(user_id="bob"), meta, {}, settings=settings))


def test_policy_fetch_failure_denies_fail_closed(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.fault = ("SELECT scopes, policy_data, condition", RuntimeError("policy read failed"))
    reg = OperationRegistry()
    meta = _op(reg)
    with pytest.raises(PermissionDeniedError, match="access denied"):
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))


def test_a_condition_that_does_not_render_as_authored_is_the_typed_refusal(ac_env, bound_app, monkeypatch):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("alice", scopes=["things"], condition={"content": ".request.path"})

    async def _boom(*_, **__):
        raise TemplateBodyError("is not a renderable template: 'x' is undefined")

    monkeypatch.setattr(bound_app.storage.resource_manager, "render_templated_text", _boom)
    reg = OperationRegistry()
    meta = _op(reg)
    with pytest.raises(PermissionDeniedError, match="the policy condition of 'alice' does not render"):
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))


@pytest.mark.parametrize("fault", [ValueError("manager bug"), NoStorageProviderError()])
def test_a_manager_fault_during_the_condition_render_is_the_generic_fail_closed_deny(
    ac_env, bound_app, monkeypatch, fault
):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("alice", scopes=["things"], condition={"content": ".request.path"})

    async def _boom(*_, **__):
        raise fault

    monkeypatch.setattr(bound_app.storage.resource_manager, "render_templated_text", _boom)
    reg = OperationRegistry()
    meta = _op(reg)
    with pytest.raises(PermissionDeniedError) as caught:
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))
    assert str(caught.value) == "access denied"
    assert caught.value.__cause__ is fault


def test_owner_policy_fetch_failure_denies_fail_closed(ac_env, bound_app, monkeypatch):
    # A fault on the owner's policy row must deny, not skip the owner's terms — otherwise a
    # delegated key escapes its owner's fence whenever that read faults.
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("key1", scopes=["things"])
    ac_env.add_policy("owner1", scopes=["things"])
    reg = OperationRegistry()
    meta = _op(reg)
    identity = CallerIdentity(user_id="key1", effective_scopes=("things",), claims={OWNER_USER_ID_CLAIM: "owner1"})

    from tai42_skeleton.access_control import policy as policy_module

    real_get_policy_at = policy_module.PolicyEnforcer.get_policy_at

    async def _fault_on_the_owner(self, user_id, version):
        if user_id == "owner1":
            raise RuntimeError("owner policy read failed")
        return await real_get_policy_at(self, user_id, version)

    monkeypatch.setattr(policy_module.PolicyEnforcer, "get_policy_at", _fault_on_the_owner)
    with pytest.raises(PermissionDeniedError, match="access denied"):
        asyncio.run(check(identity, meta, {}, settings=settings))


def test_level_pass_infra_fault_denies_fail_closed(ac_env, bound_app, monkeypatch):
    # The LEVEL pass is what hard-fences a fenced/secret operation, so an allow-on-fault
    # would open every fenced operation while the grant store was unreachable.
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("alice", scopes=["things"])
    reg = OperationRegistry()
    meta = _op(reg)

    # By module, not through the package facade: ``authz.check`` there is the FUNCTION.
    check_module = importlib.import_module("tai42_skeleton.authz.check")

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("grant resolution failed")

    monkeypatch.setattr(check_module, "role_level_decision_for_route", _boom)
    with pytest.raises(PermissionDeniedError, match="access denied"):
        asyncio.run(check(CallerIdentity(user_id="alice"), meta, {}, settings=settings))


# -- a caller-supplied path argument cannot steer the target ------------------


def _fenced_op(reg):
    """An operation at the admin-only TEMPLATED route, whose ``{target}`` segment a caller's
    path argument fills."""

    @operation(name="fence_probe", summary="Fenced probe", tags=["things"], registry=reg)
    async def fence_probe(**_):
        return {}

    meta = operation_metadata_of(fence_probe)
    meta.route_template = FENCED_TEMPLATE_ROUTE
    meta.http_method = "POST"
    return meta


def test_a_traversing_path_argument_is_denied_on_a_fenced_operation(ac_env, bound_app, fenced_template_route):
    """Read as separators, the ``/`` of ``../login/z`` would re-parent the synthesized path onto an
    operator's always-public prefix, whose short-circuit precedes the scope test, both jq passes
    and the fence. The value stays one segment, which no door of this route serves, so no layer is
    asked about a target this dispatch is not for."""
    settings = AccessControlSettings(always_public_path_prefixes=("/api/login",))
    # The caller holds the fenced route's resource but is not admin, so the fence decides.
    ac_env.add_route("/api/things/deploy/fenced", "things")
    ac_env.add_policy("narrow", scopes=["things"])
    reg = OperationRegistry()
    meta = _fenced_op(reg)

    # Non-vacuous: the canonical form of the path with the value left as it is really is under
    # the always-public prefix, so without the encoding ``check`` returns before any policy layer.
    steered = canonicalize_path("/api/things/../login/z/fenced")
    assert is_always_public_prefix(steered, settings) is True

    with pytest.raises(PermissionDeniedError, match="is not a well-formed path"):
        asyncio.run(check(CallerIdentity(user_id="narrow"), meta, {"target": "../login/z"}, settings=settings))


def test_a_path_argument_spanning_segments_is_denied_on_a_fenced_operation(ac_env, bound_app, fenced_template_route):
    """A ``/`` in a plain-segment value is encoded to ``%2F``; the fenced route is NOT
    raw-path-matched, so an encoded slash resolving to it would put authz on a form the
    router never serves. The fail-closed resolve refuses it — a miss can never read as "not
    a gated route" and drop the fence, nor pass the scope test off the route TABLE's subtree
    rows."""
    settings = AccessControlSettings()
    ac_env.add_route("/api/things", "things")
    ac_env.add_policy("narrow", scopes=["things"])
    reg = OperationRegistry()
    meta = _fenced_op(reg)
    with pytest.raises(PermissionDeniedError, match="is not a well-formed path"):
        asyncio.run(check(CallerIdentity(user_id="narrow"), meta, {"target": "a/b"}, settings=settings))


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_an_empty_or_dot_path_argument_is_denied(ac_env, bound_app, fenced_template_route, value):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things", "things")
    ac_env.add_policy("narrow", scopes=["things"])
    reg = OperationRegistry()
    meta = _fenced_op(reg)
    with pytest.raises(PermissionDeniedError, match="is not a path segment"):
        asyncio.run(check(CallerIdentity(user_id="narrow"), meta, {"target": value}, settings=settings))


def test_a_single_segment_path_argument_dispatches_the_operation(ac_env, bound_app, fenced_template_route):
    """Over-refusal guard: the legitimate shape runs for an admin, and the non-admin holding
    the same scope is denied by the LEVEL pass rather than by the synthesis."""
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/deploy/fenced", "things")
    ac_env.add_policy("root", scopes=["*"])
    ac_env.add_policy("narrow", scopes=["things"])
    reg = OperationRegistry()
    meta = _fenced_op(reg)

    asyncio.run(check(CallerIdentity(user_id="root"), meta, {"target": "deploy"}, settings=settings))

    with pytest.raises(PermissionDeniedError, match="is not permitted"):
        asyncio.run(check(CallerIdentity(user_id="narrow"), meta, {"target": "deploy"}, settings=settings))


def test_an_argument_steering_onto_another_registered_route_is_denied(ac_env, bound_app, fenced_template_route):
    """A single-segment argument can still STEER: the path it synthesizes is registered as
    its own grantable route shadowing the templated one. The decision is pinned to the route
    the operation is REGISTERED at, so it denies rather than reading the fence off the shadow."""
    settings = AccessControlSettings()
    ac_env.add_route(SHADOW_ROUTE, "things")
    ac_env.add_policy("narrow", scopes=["things"])
    reg = OperationRegistry()
    meta = _fenced_op(reg)

    # Non-vacuous: the shadow really is what the path resolves to, and it is grantable.
    resolved = resolve_route_meta(SHADOW_ROUTE, "POST")
    assert resolved is not None
    assert resolved.action == "write"

    with pytest.raises(PermissionDeniedError, match="does not resolve to the route"):
        asyncio.run(check(CallerIdentity(user_id="narrow"), meta, {"target": "shadow"}, settings=settings))


def test_an_operation_whose_route_is_not_registered_is_denied(ac_env, bound_app):
    """An operation with a route template must resolve back to a registered route or be
    denied: a miss is what a steered path reads as, and treating it as "not a gated route"
    drops the fence on the one input a caller controls."""
    settings = AccessControlSettings()
    unregistered = "/api/things/vanished"
    ac_env.add_route(unregistered, "things")
    ac_env.add_route(PROBE_ROUTES[0], "things")
    ac_env.add_policy("alice", scopes=["things"])
    reg = OperationRegistry()

    with pytest.raises(PermissionDeniedError, match="does not resolve to the route"):
        asyncio.run(check(CallerIdentity(user_id="alice"), _op(reg, route=unregistered), {}, settings=settings))

    # Non-vacuous: the same caller and policy on a REGISTERED route is allowed.
    asyncio.run(check(CallerIdentity(user_id="alice"), _op(OperationRegistry()), {}, settings=settings))


async def _reload_added_handler(request):
    """The handler of a reload-added route; never served. It exists so the recorded row is
    the one a real adapter registration produces."""
    return Response()


def test_a_route_added_by_an_in_place_reload_is_dispatchable_without_a_restart():
    """A request served while a reload re-imports the routers builds the route index before a
    reload-added route is recorded. The index follows the registry's version, so the route
    recorded afterwards is dispatchable the moment it exists — without a restart and without
    any explicit drop of the index."""
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.authz.check import _own_route
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate({})
    added = "/api/things/reload-added"

    async def run() -> None:
        async with app.app_context(manifest):
            reset_all_settings()  # the reload's settings reset drops the index
            # A request in the window builds the index before the route is registered.
            assert resolve_route_meta(added, "POST") is None
            # The reimport completes: the reload-added router declares its door and records its route.
            register_door(TEST_ROUTES_DOOR)
            route_registry.record(
                path=added,
                methods=["POST"],
                name="reload_added",
                handler=_reload_added_handler,
                summary="A route contributed by a reload-added router",
                tags=["things"],
                authed=True,
                request_model=None,
                response_model=None,
                no_body_reason="test fixture: response body not under test",
                action="write",
                door=TEST_ROUTES_DOOR.name,
            )
            try:
                meta = _op(OperationRegistry(), route=added)
                assert _own_route(meta, added, "POST").path == added
            finally:
                route_registry._routes.pop((added, ("POST",)), None)
                reset_route_index()

    asyncio.run(run())


def test_a_mounted_surface_is_absent_from_the_route_index():
    """A mounted surface (an MCP transport, the sub-MCP mount) must never resolve to a
    gated route: it carries no feature tags, so indexing it would level-gate protocol
    traffic against a tag no role can hold, while its own credential gate is the mount's."""
    route_registry.record_mounted(
        path="/app/{path:path}",
        methods=["GET", "POST"],
        name="sub_mcp_mount",
        summary="Sub-MCP app mount",
        ahead_of_handlers=False,
        door=TEST_ROUTES_DOOR.name,
    )
    reset_route_index()
    try:
        assert resolve_route_meta("/app/alpha", "POST") is None
        # Nor to the Studio catch-all, which covers the GET too and which the mount answers before.
        assert resolve_route_meta("/app/alpha", "GET") is None
    finally:
        route_registry._routes.pop(("/app/{path:path}", ("GET", "POST")), None)
        reset_route_index()


def test_every_registered_route_resolves_back_to_itself_from_its_own_template():
    """The route pin denies a synthesized path that resolves elsewhere, so every served
    route must resolve back to itself once instantiated — else the pin denies a legitimate
    dispatch. Filled with a single segment and a multi-segment (``:path``) value.

    Mounted surfaces (the MCP transports, the sub-MCP mount) are outside the subject: they
    are served by their mount behind its own credential gate and are deliberately absent
    from the resolver's index, so nothing pins a path against them."""
    param = re.compile(r"\{([^}:]+)(?::([^}]+))?\}")
    shadowed = []
    for meta in load_all_routes():
        if meta.mounted:
            continue
        for method in meta.methods:
            for filler in ("seg", "seg/two"):
                concrete = param.sub(lambda m, fill=filler: fill if m.group(2) == "path" else "seg", meta.path)
                resolved = resolve_route_meta(canonicalize_path(concrete), method)
                if resolved is None or canonicalize_path(resolved.path) != canonicalize_path(meta.path):
                    shadowed.append(f"{method} {meta.path} -> {concrete} -> {resolved.path if resolved else None}")
    assert shadowed == []


# -- HTTP <-> MCP parity -----------------------------------------------------


class _TokenVerifier:
    """Maps a bearer token to a user id for the HTTP backend."""

    def __init__(self, valid: dict[str, str]) -> None:
        self._valid = valid

    async def verify_token(self, token: str) -> AccessToken | None:
        user = self._valid.get(token)
        if user is None:
            return None
        return AccessToken(token=token, client_id=user, scopes=[], claims={"sub": user})


async def _drive_http_edge(
    verifier,
    headers: dict[str, str],
    path: str,
    settings: AccessControlSettings,
    *,
    method: str = "POST",
    inside=None,
) -> dict:
    """Drive a request through the REAL HTTP edge (auth backend + resource guard) with
    ``verifier``; on reaching the guarded app, run ``inside()`` WITHIN the bound request
    context (where the guard has bound the caller id + the auth backend's effective
    scopes) and record its result. Returns whether the app was reached (``"v"``) and the
    inside-context result (``"inside"``)."""
    reached: dict = {"v": False, "inside": None}

    async def sentinel(scope, receive, send):
        reached["v"] = True
        if inside is not None:
            reached["inside"] = await inside()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    guard = ResourceGuardMiddleware(sentinel, AccessControlVerifier(settings), settings.public_resource_id)
    backend = AccessControlAuthBackend(cast("AccessControlVerifier", verifier), settings)
    app = AccessDecisionMiddleware(guard, backend=backend, on_error=handle_auth_error)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        return None

    await app(scope, receive, send)
    return reached


async def _http_allows(headers: dict[str, str], path: str, settings: AccessControlSettings) -> bool:
    """Whether a request at ``path`` bearing ``tok-alice`` or ``tok-bob`` reached the app."""
    return await _http_reaches(_TokenVerifier({"tok-alice": "alice", "tok-bob": "bob"}), headers, path, settings)


def test_http_mcp_parity_for_same_operation(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("alice", scopes=["things"])
    ac_env.add_policy("bob", scopes=[])
    reg = OperationRegistry()
    meta = _op(reg, method="POST")

    async def mcp_allows(user: str) -> bool:
        try:
            await check(CallerIdentity(user_id=user), meta, {}, settings=settings)
            return True
        except PermissionDeniedError:
            return False

    async def run():
        # Allowed caller: allowed on BOTH edges.
        http_alice = await _http_allows({"X-Api-Key": "tok-alice"}, "/api/things/wipe", settings)
        mcp_alice = await mcp_allows("alice")
        # Denied caller: denied on BOTH edges.
        http_bob = await _http_allows({"X-Api-Key": "tok-bob"}, "/api/things/wipe", settings)
        mcp_bob = await mcp_allows("bob")
        return http_alice, mcp_alice, http_bob, mcp_bob

    http_alice, mcp_alice, http_bob, mcp_bob = asyncio.run(run())
    assert http_alice is True
    assert mcp_alice is True
    assert http_bob is False
    assert mcp_bob is False


# -- owned-key OWNER-attenuation parity (HTTP <-> MCP) ------------------------


class _OwnedKeyVerifier:
    """Maps ``tok-<key>`` to an OWNED-key access token whose claims carry the owner,
    so the HTTP backend applies owner attenuation (effective scopes = key ∩ owner)."""

    def __init__(self, key: str, owner: str) -> None:
        self._key = key
        self._owner = owner

    async def verify_token(self, token: str) -> AccessToken | None:
        if token != f"tok-{self._key}":
            return None
        return AccessToken(token=token, client_id=self._key, scopes=[], claims={OWNER_USER_ID_CLAIM: self._owner})


async def _run_owned_key_request(
    entry_path: str,
    verifier: _OwnedKeyVerifier,
    settings: AccessControlSettings,
    inside=None,
) -> dict:
    """Drive a request bearing the owned key's token through the REAL HTTP edge to ``entry_path``."""
    return await _drive_http_edge(verifier, {"X-Api-Key": f"tok-{verifier._key}"}, entry_path, settings, inside=inside)


async def _owned_key_mcp_allows(op_meta, verifier: _OwnedKeyVerifier, settings: AccessControlSettings) -> bool:
    """Whether the owned key's tool decision on ``op_meta`` allows it. Runs INSIDE the bound HTTP
    request context, reading the identity (claims -> owner reference) + scopes the guard bound —
    exactly how the request caller's tool decision resolves the caller."""

    async def inside() -> bool:
        identity = resolve_caller_identity()
        try:
            await check(identity, op_meta, {}, settings=settings)
            return True
        except PermissionDeniedError:
            return False

    reached = await _run_owned_key_request("/mcp", verifier, settings, inside=inside)
    assert reached["v"] is True  # the owned key reaches the MCP transport
    return reached["inside"]


async def _owned_key_http_allows(path: str, verifier: _OwnedKeyVerifier, settings: AccessControlSettings) -> bool:
    """Whether the owned key's request at ``path`` reached the app."""
    reached = await _run_owned_key_request(path, verifier, settings)
    return reached["v"]


def test_owned_key_attenuation_parity_http_mcp(ac_env, bound_app):
    """An owned key whose own scopes ATTENUATE to the owner's must reach the SAME
    allow/deny at BOTH edges: denied for an operation its effective (attenuated) scope
    forbids, allowed for one it permits — the MCP edge consuming the HTTP edge's
    owner-attenuated scopes, never the key's unattenuated policy scopes."""
    settings = AccessControlSettings()
    # An MCP transport entry the owned key can reach (so the guard binds its context),
    # plus a WRITE op the attenuation forbids and a READ op it permits.
    ac_env.add_route("/mcp", "read")
    ac_env.add_route("/api/things/write", "write")
    ac_env.add_route("/api/things/read", "read")
    # The key's OWN scopes are broad; the owner's are narrow → effective = {"read"}.
    ac_env.add_policy("key1", scopes=["read", "write"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    ac_env.add_policy("owner1", scopes=["read"])

    reg = OperationRegistry()

    @operation(name="write_thing", summary="Write", tags=["things"], registry=reg)
    async def _write(**_):
        return {}

    @operation(name="read_thing", summary="Read", tags=["things"], registry=reg)
    async def _read(**_):
        return {}

    op_write = operation_metadata_of(_write)
    op_write.route_template = "/api/things/write"
    op_write.http_method = "POST"
    op_read = operation_metadata_of(_read)
    op_read.route_template = "/api/things/read"
    op_read.http_method = "POST"

    verifier = _OwnedKeyVerifier("key1", "owner1")

    async def unattenuated_mcp_allows(op_meta) -> bool:
        # The pre-fix behavior: without the carried attenuation the check falls back to
        # the key's OWN (unattenuated) policy scopes. Proves the test is non-vacuous —
        # the write op would be ALLOWED over MCP without the owner-attenuation carry.
        try:
            await check(
                CallerIdentity(user_id="key1", claims={OWNER_USER_ID_CLAIM: "owner1"}), op_meta, {}, settings=settings
            )
            return True
        except PermissionDeniedError:
            return False

    async def run():
        return (
            await _owned_key_http_allows("/api/things/write", verifier, settings),
            await _owned_key_mcp_allows(op_write, verifier, settings),
            await _owned_key_http_allows("/api/things/read", verifier, settings),
            await _owned_key_mcp_allows(op_read, verifier, settings),
            await unattenuated_mcp_allows(op_write),
        )

    http_write, mcp_write, http_read, mcp_read, unattenuated_write = asyncio.run(run())

    # The attenuation FORBIDS write: denied on BOTH edges (parity).
    assert http_write is False
    assert mcp_write is False
    # The attenuation PERMITS read: allowed on BOTH edges (parity).
    assert http_read is True
    assert mcp_read is True
    # Non-vacuous: without the owner-attenuation carry the MCP edge would have ALLOWED
    # write (the key's unattenuated scopes include it) — the gap the carry closes.
    assert unattenuated_write is True


# -- owned-key OWNER-CONDITION parity (HTTP <-> MCP) --------------------------


def test_owned_key_owner_condition_parity_http_mcp(ac_env, bound_app):
    """An owned/delegated key whose OWNER's policy carries a path-sensitive jq
    condition (permits the transport path, DENIES an operation path) must reach the
    SAME allow/deny at BOTH edges: the MCP tool edge runs the owner's condition as a
    SECOND enforce pass over the synthesized operation path, exactly as the HTTP edge
    does. The write deny comes purely from the owner CONDITION (both key and owner
    scopes permit the op), isolating the owner-condition gap from scope attenuation."""
    settings = AccessControlSettings()
    # A transport the owned key can reach (so the guard binds its context), plus a
    # WRITE op the owner condition FORBIDS and a READ op it PERMITS.
    ac_env.add_route("/mcp", "read")
    ac_env.add_route("/api/things/write", "write")
    ac_env.add_route("/api/things/read", "read")
    # Key + owner both hold read+write, so effective scopes permit BOTH ops — the
    # write deny is decided ONLY by the owner's path-sensitive jq condition.
    ac_env.add_policy("key1", scopes=["read", "write"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    ac_env.add_policy("owner1", scopes=["read", "write"], condition={"content": '.request.path != "/api/things/write"'})

    reg = OperationRegistry()

    @operation(name="write_thing", summary="Write", tags=["things"], registry=reg)
    async def _write(**_):
        return {}

    @operation(name="read_thing", summary="Read", tags=["things"], registry=reg)
    async def _read(**_):
        return {}

    op_write = operation_metadata_of(_write)
    op_write.route_template = "/api/things/write"
    op_write.http_method = "POST"
    op_read = operation_metadata_of(_read)
    op_read.route_template = "/api/things/read"
    op_read.http_method = "POST"

    verifier = _OwnedKeyVerifier("key1", "owner1")

    async def no_claims_mcp_allows(op_meta) -> bool:
        # Effective scopes carried, but NO claims: the owner the key's STORED policy names
        # still drives the owner pass, and a caller whose claims do not carry that owner is
        # refused outright — a missing claim can never skip the owner's condition.
        try:
            await check(
                CallerIdentity(user_id="key1", effective_scopes=("read", "write"), claims=None),
                op_meta,
                {},
                settings=settings,
            )
            return True
        except PermissionDeniedError:
            return False

    async def run():
        return (
            await _owned_key_http_allows("/api/things/write", verifier, settings),
            await _owned_key_mcp_allows(op_write, verifier, settings),
            await _owned_key_http_allows("/api/things/read", verifier, settings),
            await _owned_key_mcp_allows(op_read, verifier, settings),
            await no_claims_mcp_allows(op_write),
        )

    http_write, mcp_write, http_read, mcp_read, no_claims_write = asyncio.run(run())

    # The owner condition FORBIDS write: denied on BOTH edges (parity).
    assert http_write is False
    assert mcp_write is False
    # The owner condition PERMITS read: allowed on BOTH edges (parity).
    assert http_read is True
    assert mcp_read is True
    # Without the claims carry the edge refuses (the stored owner is not the claimed one).
    assert no_claims_write is False


@pytest.mark.parametrize(
    ("key_used", "owner_used", "admitted"),
    [("0", "5", False), ("5", "0", True), ("0", "not-json", False)],
    ids=["owner-over-the-limit", "key-over-the-limit", "owner-usage-unreadable"],
)
def test_the_owner_condition_reads_the_owners_own_usage(ac_env, bound_app, monkeypatch, key_used, owner_used, admitted):
    settings = AccessControlSettings()
    usage = {
        f"{settings.context_prefix}key1": {"used": key_used},
        f"{settings.context_prefix}owner1": {"used": owner_used},
    }
    install_access_control_stores(monkeypatch, ac_env, FakeRedis(hashes=usage))
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("key1", scopes=["things"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    ac_env.add_policy(
        "owner1", scopes=["things"], policy_data={"limit": 5}, condition={"content": ".context.used < .policy.limit"}
    )
    meta = _op(OperationRegistry())
    identity = CallerIdentity(user_id="key1", effective_scopes=("things",), claims={OWNER_USER_ID_CLAIM: "owner1"})
    with contextlib.nullcontext() if admitted else pytest.raises(PermissionDeniedError, match="access denied"):
        asyncio.run(check(identity, meta, {}, settings=settings))


def test_owned_key_denied_when_owner_disabled(ac_env, bound_app):
    """The owner second-pass mirrors the HTTP backend fail-closed: a delegated key
    whose owner is DISABLED is denied at the tool edge (before the scope check)."""
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("key1", scopes=["things"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    ac_env.add_policy("owner1", scopes=["things"], policy_data={"disabled": True})
    reg = OperationRegistry()
    meta = _op(reg, method="POST")
    identity = CallerIdentity(user_id="key1", effective_scopes=("things",), claims={OWNER_USER_ID_CLAIM: "owner1"})
    with pytest.raises(PermissionDeniedError, match="owner is disabled"):
        asyncio.run(check(identity, meta, {}, settings=settings))


def test_owned_key_denied_when_owner_has_no_policy(ac_env, bound_app):
    """The owner second-pass mirrors the HTTP backend fail-closed: a delegated key
    whose owner has NO policy (no scopes, no condition) is denied at the tool edge."""
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("key1", scopes=["things"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    ac_env.add_policy("owner1", scopes=[])
    reg = OperationRegistry()
    meta = _op(reg, method="POST")
    identity = CallerIdentity(user_id="key1", effective_scopes=("things",), claims={OWNER_USER_ID_CLAIM: "owner1"})
    with pytest.raises(PermissionDeniedError, match="owner has no policy"):
        asyncio.run(check(identity, meta, {}, settings=settings))


# -- identity-claims parity (HTTP <-> MCP) ------------------------------------


class _ClaimsVerifier:
    """Maps ``tok-<user>`` to an access token carrying arbitrary verified claims, so
    a policy condition referencing ``.identity.*`` evaluates over real claims."""

    def __init__(self, user: str, claims: dict) -> None:
        self._user = user
        self._claims = claims

    async def verify_token(self, token: str) -> AccessToken | None:
        if token != f"tok-{self._user}":
            return None
        return AccessToken(token=token, client_id=self._user, scopes=[], claims=self._claims)


async def _http_reaches(
    verifier, headers: dict[str, str], path: str, settings: AccessControlSettings, method: str = "POST"
) -> bool:
    """Whether a request through the REAL HTTP edge with ``verifier`` reached the guarded app (allowed vs denied)."""
    return (await _drive_http_edge(verifier, headers, path, settings, method=method))["v"]


def test_identity_claims_parity_http_mcp(ac_env, bound_app):
    """A policy condition referencing ``.identity.*`` (a NEGATIVE predicate an empty
    identity would satisfy) must reach the SAME decision at BOTH edges: the MCP tool
    edge builds its jq context with the caller's real token claims, exactly as the HTTP
    edge does — never an empty identity that flips a negative predicate deny→allow."""
    settings = AccessControlSettings()
    ac_env.add_route("/api/things/wipe", "things")
    # A negative predicate: a null (empty-identity) ``.identity.suspended`` would satisfy
    # it (null != true), so an empty identity flips a suspended caller's deny to allow.
    ac_env.add_policy("alice", scopes=["things"], condition={"content": ".identity.suspended != true"})
    reg = OperationRegistry()
    meta = _op(reg, method="POST")

    suspended = {"sub": "alice", "suspended": True}
    active = {"sub": "alice", "suspended": False}

    async def mcp_allows(claims) -> bool:
        try:
            await check(
                CallerIdentity(user_id="alice", effective_scopes=("things",), claims=claims),
                meta,
                {},
                settings=settings,
            )
            return True
        except PermissionDeniedError:
            return False

    headers = {"X-Api-Key": "tok-alice"}
    path = "/api/things/wipe"

    async def run():
        return (
            await _http_reaches(_ClaimsVerifier("alice", suspended), headers, path, settings),
            await mcp_allows(suspended),
            await _http_reaches(_ClaimsVerifier("alice", active), headers, path, settings),
            await mcp_allows(active),
            await mcp_allows(None),
        )

    http_susp, mcp_susp, http_active, mcp_active, empty_identity_susp = asyncio.run(run())

    # Suspended: denied on BOTH edges (parity).
    assert http_susp is False
    assert mcp_susp is False
    # Active: allowed on BOTH edges (parity).
    assert http_active is True
    assert mcp_active is True
    # Non-vacuous: an EMPTY identity (the pre-fix seam) flips the negative predicate to
    # allow — the suspended caller would have been ALLOWED over MCP.
    assert empty_identity_susp is True


# -- the identity a request binds, decided at the tool edge ---------------------


async def _bound_identity_tool_allows(verifier, user: str, op_meta, settings: AccessControlSettings) -> bool:
    """Whether a tool call made inside ``user``'s request, on the identity the request bound, is allowed."""

    async def inside() -> bool:
        identity = get_execution_identity()
        assert identity is not None
        try:
            await check(identity, op_meta, {}, settings=settings)
            return True
        except PermissionDeniedError:
            return False

    reached = await _drive_http_edge(verifier, {"X-Api-Key": f"tok-{user}"}, "/mcp", settings, inside=inside)
    assert reached["v"] is True
    return reached["inside"]


@pytest.mark.parametrize(("email", "allowed"), [("a@site.example", True), ("b@site.example", False)])
def test_a_rule_on_a_sign_in_detail_is_judged_alike_through_a_route_and_a_tool(ac_env, bound_app, email, allowed):
    settings = AccessControlSettings()
    ac_env.add_route("/mcp", "things")
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy(
        "alice",
        scopes=["things"],
        condition={"content": '.request.path == "/mcp" or .identity.email == "a@site.example"'},
    )
    meta = _op(OperationRegistry(), method="POST")
    verifier = _ClaimsVerifier("alice", {"sub": "alice", "email": email})

    async def run():
        return (
            await _http_reaches(verifier, {"X-Api-Key": "tok-alice"}, "/api/things/wipe", settings),
            await _bound_identity_tool_allows(verifier, "alice", meta, settings),
        )

    assert asyncio.run(run()) == (allowed, allowed)


def test_a_background_identity_is_still_refused_a_rule_on_a_sign_in_detail(ac_env, bound_app):
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("alice", scopes=["things"], condition={"content": '.identity.email == "a@site.example"'})
    meta = _op(OperationRegistry(), method="POST")
    identity = CallerIdentity(
        user_id="alice", principal="alice", claims={"email": "a@site.example"}, key_fingerprint=""
    )
    with pytest.raises(PermissionDeniedError, match="not evaluable at a fire"):
        asyncio.run(check(identity, meta, {}, settings=AccessControlSettings()))


def test_a_key_wider_than_its_owner_is_refused_as_a_tool_what_the_route_refuses(ac_env, bound_app):
    settings = AccessControlSettings()
    ac_env.add_route("/mcp", "read")
    ac_env.add_route("/api/things/write", "write")
    ac_env.add_policy(
        "key1", scopes=["read", "write"], policy_data={OWNER_USER_ID_CLAIM: "owner1", KEY_FINGERPRINT_CLAIM: "fp-1"}
    )
    ac_env.add_policy("owner1", scopes=["read"])
    meta = _op(OperationRegistry(), route="/api/things/write", method="POST")
    verifier = _OwnedKeyVerifier("key1", "owner1")

    async def run():
        return (
            await _owned_key_http_allows("/api/things/write", verifier, settings),
            await _bound_identity_tool_allows(verifier, "key1", meta, settings),
        )

    assert asyncio.run(run()) == (False, False)


def test_a_request_identity_whose_key_was_minted_again_is_refused_at_its_next_tool_call(ac_env, bound_app):
    ac_env.add_route("/api/things/wipe", "things")
    ac_env.add_policy("key1", scopes=["things"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-2"})
    meta = _op(OperationRegistry(), method="POST")
    identity = CallerIdentity(user_id="key1", principal="key1", claims={}, key_fingerprint="fp-1", is_request=True)
    with pytest.raises(PermissionDeniedError, match="no longer matches the bound identity"):
        asyncio.run(check(identity, meta, {}, settings=AccessControlSettings()))


# -- the always-public login surface (HTTP <-> MCP parity) --------------------

_LOGIN_PATH = "/api/login/methods"


async def _login_route_handler(request):
    """Handler of the always-public login-methods route; never served here."""
    return Response()


@contextlib.contextmanager
def _recorded_login_route(*, pre_auth: bool = True):
    """Record the public login route for the test, restoring the prior surface after.

    ``check``'s route pin resolves through the global table, so the row must be present on
    its own footing rather than depending on the login router's once-per-process import."""
    key = (_LOGIN_PATH, ("GET",))
    prior = route_registry._routes.get(key)
    generation = route_registry._generation.write_target()
    served, shapes = dict(generation.served), list(generation.shapes)
    # The first row of an address stays, so one already served makes way for this declaration.
    generation.served.pop(key, None)
    generation.shapes[:] = [entry for entry in shapes if entry.meta.path != _LOGIN_PATH]
    route_registry.record(
        path=_LOGIN_PATH,
        methods=["GET"],
        name="login_methods",
        handler=_login_route_handler,
        summary="The public login-methods route",
        tags=["login"],
        authed=False,
        public=True,
        pre_auth=pre_auth,
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        door=TEST_ROUTES_DOOR.name,
    )
    reset_route_index()
    try:
        yield
    finally:
        if prior is None:
            route_registry._routes.pop(key, None)
        else:
            route_registry._routes[key] = prior
        generation.served, generation.shapes = served, shapes
        reset_route_index()


def test_pre_auth_operation_short_circuits_every_policy_layer(ac_env, bound_app, monkeypatch):
    """A route declaring ``pre_auth`` is admitted at the tool edge before any policy read,
    jq pass or LEVEL pass, exactly as the auth backend admits it at step 0.

    A route-table public PIN on a route that declares no ``pre_auth`` is the other kind of
    publicness: there the HTTP edge does run all three passes for an authenticated caller,
    so the tool edge does too."""
    settings = AccessControlSettings()
    reg = OperationRegistry()
    meta = _op(reg, route=_LOGIN_PATH, method="GET")

    # The maximal non-admin grant map: ``write`` on every grantable tag. The login surface
    # is ``authed=False``, so its tag is not grantable and the LEVEL pass still denies.
    async def _max_grants(role_name: str, version: int):
        return dict.fromkeys(grantable_feature_tags(), "write")

    monkeypatch.setattr(role_grants_module, "resolve_role_grants", _max_grants)
    ac_env.add_policy("viewer1", scopes=[], policy_data={ROLE_POINTER_KEY: "editor"}, condition={"content": "true"})
    identity = CallerIdentity(user_id="viewer1", effective_scopes=())

    async def declared():
        # No route row and no scope: the short-circuit precedes both.
        await check(identity, meta, {}, settings=settings)
        return await _http_reaches(
            _ClaimsVerifier("viewer1", {"sub": "viewer1"}),
            {"X-Api-Key": "tok-viewer1"},
            _LOGIN_PATH,
            settings,
            method="GET",
        )

    # The same path over HTTP is public for everyone: the two edges agree.
    with _recorded_login_route():
        assert asyncio.run(declared()) is True

    async def undeclared():
        ac_env.add_route(_LOGIN_PATH, settings.public_resource_id)
        with pytest.raises(PermissionDeniedError, match=f"GET {_LOGIN_PATH} is not permitted"):
            await check(identity, meta, {}, settings=settings)

    # Non-vacuous: without the declaration the path is an ordinary route-table public pin,
    # and the LEVEL pass denies.
    with _recorded_login_route(pre_auth=False):
        asyncio.run(undeclared())


# -- an any-authenticated route (HTTP <-> MCP parity) -------------------------


def test_any_authenticated_operation_admits_a_scoped_key_at_both_edges(ac_env, bound_app, monkeypatch):
    """A route declaring ``any_authenticated`` is reachable by any authenticated identity
    whatever its scopes: the HTTP resource guard admits it before table resolution, and
    the tool edge drops the scope test for it the same way. The jq fences and the per-tag
    LEVEL pass still run at both edges."""
    from tai42_skeleton.operations.api_keys.me import get_me
    from tai42_skeleton.operations.decorator import operation_metadata_of

    settings = AccessControlSettings()
    meta = operation_metadata_of(get_me)
    path = meta.route_template
    assert path is not None
    route = resolve_route_meta(path, "GET")
    assert route is not None
    assert route.any_authenticated

    async def _max_grants(role_name: str, version: int):
        return dict.fromkeys(grantable_feature_tags(), "write")

    monkeypatch.setattr(role_grants_module, "resolve_role_grants", _max_grants)
    # A scoped key: its one scope covers nothing the route table maps for the route.
    ac_env.add_policy(
        "scoped1", scopes=["things"], policy_data={ROLE_POINTER_KEY: "editor"}, condition={"content": "true"}
    )
    identity = CallerIdentity(user_id="scoped1", effective_scopes=("things",))

    async def run() -> bool:
        await check(identity, meta, {}, settings=settings)
        return await _http_reaches(
            _ClaimsVerifier("scoped1", {"sub": "scoped1"}), {"X-Api-Key": "tok-scoped1"}, path, settings, method="GET"
        )

    assert asyncio.run(run()) is True

    # Non-vacuous: the jq fence still applies at the tool edge.
    ac_env.add_policy(
        "fenced1", scopes=["things"], policy_data={ROLE_POINTER_KEY: "editor"}, condition={"content": "false"}
    )
    with pytest.raises(PermissionDeniedError):
        asyncio.run(check(CallerIdentity(user_id="fenced1", effective_scopes=("things",)), meta, {}, settings=settings))


# -- the MCP tool-pick read: a read-level door with a per-server fence ----------------------


def _advertised_tools_meta():
    from tai42_skeleton.operations.decorator import operation_metadata_of
    from tai42_skeleton.operations.manifest.runtime import list_mcp_advertised_tools

    meta = operation_metadata_of(list_mcp_advertised_tools)
    assert meta.route_template == "/api/mcp-status/{title}/advertised-tools"
    assert meta.http_method == "GET"
    return meta


@pytest.mark.parametrize(("level", "allowed"), [("none", False), ("read", True), ("write", True)])
def test_the_advertised_tools_read_needs_a_read_level_grant(ac_env, bound_app, monkeypatch, level, allowed):
    settings = AccessControlSettings()
    meta = _advertised_tools_meta()

    async def _grants(role_name: str, version: int):
        return dict.fromkeys(grantable_feature_tags(), level)

    monkeypatch.setattr(role_grants_module, "resolve_role_grants", _grants)
    ac_env.add_policy("u1", scopes=["*"], policy_data={ROLE_POINTER_KEY: "editor"}, condition={"content": "true"})
    identity = CallerIdentity(user_id="u1")

    if allowed:
        asyncio.run(check(identity, meta, {"title": "acme"}, settings=settings))
    else:
        with pytest.raises(PermissionDeniedError):
            asyncio.run(check(identity, meta, {"title": "acme"}, settings=settings))


def test_a_condition_admitting_one_server_fences_the_advertised_tools_read_at_both_edges(
    ac_env, bound_app, monkeypatch
):
    settings = AccessControlSettings()
    meta = _advertised_tools_meta()

    async def _grants(role_name: str, version: int):
        return dict.fromkeys(grantable_feature_tags(), "write")

    monkeypatch.setattr(role_grants_module, "resolve_role_grants", _grants)
    ac_env.add_policy(
        "u1",
        scopes=["*"],
        policy_data={ROLE_POINTER_KEY: "editor"},
        condition={"content": '.request.path == "/api/mcp-status/acme/advertised-tools"'},
    )
    identity = CallerIdentity(user_id="u1")
    verifier = _ClaimsVerifier("u1", {"sub": "u1"})

    asyncio.run(check(identity, meta, {"title": "acme"}, settings=settings))
    with pytest.raises(PermissionDeniedError, match="policy condition rejected"):
        asyncio.run(check(identity, meta, {"title": "other"}, settings=settings))

    async def reaches(path: str) -> bool:
        return await _http_reaches(verifier, {"X-Api-Key": "tok-u1"}, path, settings, method="GET")

    assert asyncio.run(reaches("/api/mcp-status/acme/advertised-tools")) is True
    assert asyncio.run(reaches("/api/mcp-status/other/advertised-tools")) is False


# -- self-service operations at the tool edge: no level needed ------------------------------


def test_a_self_service_operation_needs_no_level_at_the_tool_edge(ac_env, bound_app, monkeypatch):
    # The tool edge runs the same per-tag decision as the HTTP gate: a role whose grant map
    # holds no tag still dispatches a self-service operation (minting its own key), while a
    # non-self-service write under the same prefix stays denied for want of a level.
    from tai42_skeleton.operations.api_keys.keys import create_api_key
    from tai42_skeleton.operations.api_keys.scopes import add_scope_url
    from tai42_skeleton.operations.decorator import operation_metadata_of

    settings = AccessControlSettings()

    async def _grants(role_name: str, version: int):
        return {}

    monkeypatch.setattr(role_grants_module, "resolve_role_grants", _grants)
    ac_env.add_policy("u1", scopes=["*"], policy_data={ROLE_POINTER_KEY: "viewer"}, condition={"content": "true"})
    identity = CallerIdentity(user_id="u1")

    mint = operation_metadata_of(create_api_key)
    mint_route = resolve_route_meta(mint.route_template or "", "POST")
    assert mint_route is not None
    assert mint_route.self_service is True
    asyncio.run(check(identity, mint, {}, settings=settings))

    with pytest.raises(PermissionDeniedError, match="is not permitted"):
        asyncio.run(check(identity, operation_metadata_of(add_scope_url), {}, settings=settings))
