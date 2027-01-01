"""The derived capability projection: the coverage matrix, the jq-exactness, the
sub-MCP / tools / pattern derivation, the version-keyed cache, and the core
``projection ⊆ gate`` property pin.

Every scenario runs the REAL enforcer + verifier over the ``FakeAccessControlPg`` store
and ``FakeRedis``; the live-registry seams (route registry, sub-MCP store, tool/agent
registries) are the module's monkeypatch points so a scenario controls the surface.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from importlib import import_module
from types import SimpleNamespace

import pytest
from starlette.authentication import AuthenticationError
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.models import PATH_COVERAGE_VECTORS, PATTERN_OPEN_PREFIX_VECTORS, JqAuthContext
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data.jq_library_provider import bound_view
from tests._route_generations import ProbeRoute, commit_generation

from tai42_skeleton.access_control import policy as policy_module
from tai42_skeleton.access_control import policy_version, projection
from tai42_skeleton.access_control.path_canon import canonicalize_path, routed_path, under_prefix
from tai42_skeleton.access_control.policy import PolicyEnforcer, RenderedCondition
from tai42_skeleton.access_control.projection import RouteEntry, build_projection, synthetic_full_projection
from tai42_skeleton.access_control.projection_pattern_sampling import pattern_open_prefix
from tai42_skeleton.access_control.role_gate import resolve_route_meta
from tai42_skeleton.access_control.role_surface import EDITOR_JQ
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.verifier import AccessControlVerifier
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.sub_mcp_app import sub_mcp_access_pattern, sub_mcp_mount_url

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.jq_owner_views import serve_broken_library, serve_owner_views
from .conftest import FakeAccessControlPg, FakeRedis, install_access_control_redis


def _areturn(value):
    async def _f():
        return value

    return _f


def _routes(*specs: tuple[str, list[str]]):
    return [SimpleNamespace(path=path, methods=list(methods)) for path, methods in specs]


class _Env:
    def __init__(self, pg: FakeAccessControlPg, redis: FakeRedis, mp: pytest.MonkeyPatch) -> None:
        self.pg = pg
        self.redis = redis
        self.mp = mp

    def routes(self, *specs: tuple[str, list[str]]) -> None:
        self.mp.setattr(projection, "_registry_routes", lambda: _routes(*specs))

    def sub_mcp(self, mapping: dict) -> None:
        self.mp.setattr(projection, "_sub_mcp_routes", _areturn(mapping))

    def tools(self, names: list[str]) -> None:
        self.mp.setattr(projection, "_all_registry_tools", _areturn(list(names)))


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg, bound_app) -> Iterator[_Env]:
    redis = FakeRedis(strings={}, hashes={})
    rctx = client_ctx_yielding(redis)
    monkeypatch.setattr(policy_module, "client_ctx", rctx)
    install_access_control_redis(monkeypatch, redis)
    # Default-empty live seams; each test overrides what it exercises.
    monkeypatch.setattr(projection, "_registry_routes", list)
    monkeypatch.setattr(projection, "_sub_mcp_routes", _areturn({}))
    monkeypatch.setattr(projection, "_all_registry_tools", _areturn([]))
    projection.reset_projection_cache()
    try:
        yield _Env(pg, redis, monkeypatch)
    finally:
        projection.reset_projection_cache()


# -- pattern sampler + digest + frozen wrapper (pure helpers) ----------------


def test_sample_path_for_pattern_variants():
    assert projection._sample_path_for_pattern(r"^/api/x/\d+$", canonicalize_path) == "/api/x/1"
    assert projection._sample_path_for_pattern(r"/a/[^/]+", canonicalize_path) == "/a/a"
    sample = projection._sample_path_for_pattern(r"^/(foo|bar)/\w+$", canonicalize_path)
    assert sample is not None
    assert re.compile(r"^/(foo|bar)/\w+$").fullmatch(sample)
    # A UUID-shaped class samples its range floor and validates.
    uuid_sample = projection._sample_path_for_pattern(r"^/x/[0-9a-f]{8}$", canonicalize_path)
    assert uuid_sample is not None
    assert re.compile(r"^/x/[0-9a-f]{8}$").fullmatch(uuid_sample)


def test_a_sample_path_takes_the_form_its_pattern_is_matched_on():
    assert projection._sample_path_for_pattern(r"^/x/[^/]+/$", routed_path) == "/x/a/"
    assert projection._sample_path_for_pattern(r"^/x/[^/]+/$", canonicalize_path) is None


def test_sample_path_for_pattern_unsupported_returns_none():
    assert projection._sample_path_for_pattern(r"^(a)\1$", canonicalize_path) is None  # backreference
    assert projection._sample_path_for_pattern(r"[", canonicalize_path) is None  # invalid regex


def test_claims_digest_is_stable_and_order_independent():
    assert projection._claims_digest({"a": 1, "b": 2}) == projection._claims_digest({"b": 2, "a": 1})
    assert projection._claims_digest({"a": 1}) != projection._claims_digest({"a": 2})


def test_claims_digest_non_serializable_raises():
    with pytest.raises(TypeError):
        projection._claims_digest({"x": object()})


def test_frozen_claims_hash_and_eq_key_on_digest_only():
    w1 = projection._FrozenClaims({"a": 1}, "dig")
    w2 = projection._FrozenClaims({"totally": "different"}, "dig")
    assert w1 == w2
    assert hash(w1) == hash(w2)
    assert w1 != projection._FrozenClaims({}, "other")
    assert w1 != "not-a-wrapper"


# -- coverage matrix ---------------------------------------------------------


async def test_admin_projection_is_total_without_jq(env: _Env):
    env.pg.add_policy("admin1", scopes=["*"])  # condition-free wildcard = admin
    env.pg.add_route("/api/tools", "tools-read")
    env.pg.add_route("/api/run-tool", "tools-run")
    env.routes(("/api/tools", ["GET"]), ("/api/run-tool", ["POST"]), ("/api/auth/me", ["GET"]))
    env.tools(["alpha", "beta"])
    with bound_caller_identity("admin1", is_admin=True):
        result = await build_projection("admin1", ["*"], {})
    assert result.admin is True
    assert result.owner_user_id is None
    assert {r.path for r in result.routes} == {"/api/tools", "/api/run-tool", "/api/auth/me"}
    # A global tool-run door is projected → every registry tool.
    assert result.tools == ["alpha", "beta"]
    assert result.mintable is True


async def test_a_built_projection_reports_access_control_on(env: _Env):
    env.pg.add_policy("u1", scopes=["s"])
    result = await build_projection("u1", ["s"], {})
    assert result.access_control_enabled is True


def test_the_gate_off_projection_reports_access_control_off():
    assert synthetic_full_projection().access_control_enabled is False


async def test_scoped_caller_projects_only_covered_routes(env: _Env):
    env.pg.add_policy("u1", scopes=["tools-read"])
    env.pg.add_route("/api/tools", "tools-read")
    env.pg.add_route("/api/run-tool", "tools-run")
    env.routes(("/api/tools", ["GET"]), ("/api/run-tool", ["POST"]))
    result = await build_projection("u1", ["tools-read"], {})
    assert result.admin is False
    assert {r.path for r in result.routes} == {"/api/tools"}
    # No global door projected → tools falls back to the (empty) sub-MCP union.
    assert result.tools == []


async def test_deny_wins_requires_all_resolved_scopes(env: _Env):
    # A path resolving (through tiers) to two protected ids needs BOTH covered.
    env.pg.add_route("/api/mixed", "s-a")
    env.pg.add_route("/api/mixed-template", "s-b", pattern=r"^/api/mixed$")
    env.routes(("/api/mixed", ["GET"]))
    env.pg.add_policy("partial", scopes=["s-a"])
    partial = await build_projection("partial", ["s-a"], {})
    assert {r.path for r in partial.routes} == set()
    env.pg.add_policy("full", scopes=["s-a", "s-b"])
    full = await build_projection("full", ["s-a", "s-b"], {})
    assert {r.path for r in full.routes} == {"/api/mixed"}


async def test_editor_projects_me_and_non_auth_but_not_admin_area(env: _Env):
    env.pg.add_policy("editor1", scopes=["*"], condition={"content": EDITOR_JQ})
    env.pg.add_route("/api/auth/scopes", "auth-api")
    env.pg.add_route("/api/tools", "tools")
    env.routes(
        ("/api/auth/me", ["GET"]),
        ("/api/auth/scopes", ["GET", "POST"]),
        ("/api/tools", ["GET", "POST"]),
    )
    result = await build_projection("editor1", ["*"], {})
    routes = {r.path: r.methods for r in result.routes}
    assert routes["/api/auth/me"] == ["GET"]
    assert routes["/api/auth/scopes"] == ["GET"]  # POST fenced (scope administration)
    assert set(routes["/api/tools"]) == {"GET", "POST"}


async def test_owned_key_projects_intersection_and_respects_owner_condition(env: _Env):
    # A ["*"] key owned by a scoped owner that fences to a single path: the projection
    # shows the attenuated intersection AND the owner second-pass denial.
    env.pg.add_principal("owner1", kind="human", display_name="Owner One")
    env.pg.add_policy("key1", scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    env.pg.add_policy("owner1", scopes=["tools", "other"], condition={"content": '.request.path == "/api/tools"'})
    env.pg.add_route("/api/tools", "tools")
    env.pg.add_route("/api/other", "other")
    env.routes(("/api/tools", ["GET"]), ("/api/other", ["GET"]))
    result = await build_projection("key1", ["tools", "other"], {OWNER_USER_ID_CLAIM: "owner1"})
    assert result.admin is False  # a key of a conditioned owner is never admin
    assert result.owner_user_id == "owner1"
    # The key's principal is its owner.
    assert result.principal is not None
    assert result.principal.user_id == "owner1"
    assert result.principal.display_name == "Owner One"
    # /api/other is scope-covered but the owner condition denies it.
    assert {r.path for r in result.routes} == {"/api/tools"}


@pytest.mark.parametrize(
    ("key_used", "owner_used", "paths"),
    [("0", "5", set()), ("5", "0", {"/api/tools"})],
    ids=["owner-over-the-limit", "key-over-the-limit"],
)
async def test_the_owner_condition_reads_the_owners_own_usage(
    env: _Env, key_used: str, owner_used: str, paths: set[str]
):
    settings = access_control_settings()
    env.pg.add_principal("owner1", kind="human", display_name="Owner One")
    env.pg.add_policy("key1", scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    env.pg.add_policy(
        "owner1", scopes=["tools"], policy_data={"limit": 5}, condition={"content": ".context.used < .policy.limit"}
    )
    await env.redis.hset(f"{settings.context_prefix}key1", {"used": key_used})
    await env.redis.hset(f"{settings.context_prefix}owner1", {"used": owner_used})
    env.pg.add_route("/api/tools", "tools")
    env.routes(("/api/tools", ["GET"]))
    result = await build_projection("key1", ["tools"], {OWNER_USER_ID_CLAIM: "owner1"})
    assert {route.path for route in result.routes} == paths


async def test_conditions_compose_in_the_holders_view_bound_once_per_build(env: _Env):
    asked = serve_owner_views(owner1='def open: .request.path == "/api/tools";', key1="def open: false;")
    env.pg.add_principal("owner1", kind="human", display_name="Owner One")
    env.pg.add_policy("key1", scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "owner1"}, condition={"content": "open"})
    env.pg.add_policy("owner1", scopes=["*"], condition={"content": "open"})
    env.pg.add_route("/api/tools", "tools")
    env.pg.add_route("/api/other", "other")
    env.routes(("/api/tools", ["GET", "POST"]), ("/api/other", ["GET"]))
    result = await build_projection("key1", ["*"], {OWNER_USER_ID_CLAIM: "owner1"})
    assert {r.path: r.methods for r in result.routes} == {"/api/tools": ["GET", "POST"]}
    assert asked == ["owner1"]


async def test_a_library_that_does_not_build_is_a_fault_of_a_conditioned_projection(env: _Env):
    serve_broken_library()
    env.pg.add_policy("u1", scopes=["*"], condition={"content": "true"})
    env.pg.add_policy("plain", scopes=["s"])
    with pytest.raises(policy_module.PolicyEvaluationError, match="call each other in a cycle"):
        await build_projection("u1", ["*"], {})
    assert (await build_projection("plain", ["s"], {})).routes == []


async def test_projection_principal_of_a_session_is_the_human(env: _Env):
    # A session / top-level principal carries no owner claim, so ITS OWN id names the
    # principal — the human behind the session.
    env.pg.add_principal("human1", kind="human", display_name="Human One")
    env.pg.add_policy("human1", scopes=["*"])
    result = await build_projection("human1", ["*"], {})
    assert result.principal is not None
    assert result.principal.user_id == "human1"
    assert result.principal.kind == "human"


async def test_projection_key_with_no_principal_row_is_an_invariant_error(env: _Env):
    # An api key naming an owner principal that has no principal row is an ownerless
    # credential — a loud invariant breach, never a null principal.
    env.pg.add_policy("key1", scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "ghost-owner"})
    env.pg.add_policy("ghost-owner", scopes=["*"])
    with pytest.raises(RuntimeError, match="ownerless credential"):
        await build_projection("key1", ["*"], {OWNER_USER_ID_CLAIM: "ghost-owner"})


# -- sub-MCP / tools --------------------------------------------------------


async def test_sub_mcp_filtered_by_mount_coverage(env: _Env):
    env.pg.add_policy("u1", scopes=["mcp-app"])
    env.pg.add_route(sub_mcp_mount_url("relay"), "mcp-app")
    env.pg.add_route(sub_mcp_mount_url("secret"), "secret-scope")
    env.sub_mcp(
        {
            "relay": SimpleNamespace(tools=["t1"], transport="http"),
            "secret": SimpleNamespace(tools=["t2"], transport="http"),
        }
    )
    with bound_caller_identity("u1"):
        result = await build_projection("u1", ["mcp-app"], {})
    assert {e.slug for e in result.sub_mcp} == {"relay"}  # secret mount uncovered
    # No global tool door → tools is the union of the ALLOWED sub-MCP mounts' tools.
    assert result.tools == ["t1"]


async def test_sub_mcp_entry_carries_the_served_mount(env: _Env):
    # Each projected mount carries the URL it is served at and the access pattern a route row
    # maps its sub-paths by, so a client never rebuilds either.
    env.pg.add_policy("u1", scopes=["mcp-app"])
    env.pg.add_route(sub_mcp_mount_url("relay"), "mcp-app")
    env.sub_mcp({"relay": SimpleNamespace(tools=["t1"], transport="http")})
    result = await build_projection("u1", ["mcp-app"], {})
    [entry] = result.sub_mcp
    assert (entry.mount_url, entry.access_pattern) == ("/app/relay", r"^/app/relay/.*$")


async def test_served_access_pattern_is_the_one_the_verifier_matches(env: _Env):
    # A route row stored with the served URL and access pattern (what the studio sends
    # verbatim) maps a real request under the mount to that row's scope.
    settings = access_control_settings()
    slug = "chat-line"
    env.pg.add_route(sub_mcp_mount_url(slug), "mcp-app", pattern=sub_mcp_access_pattern(slug))
    verifier = AccessControlVerifier(settings, providers=[])
    assert await verifier.resolve_resource_ids(f"/app/{slug}/x", method="POST") == ["mcp-app"]
    # The pattern is anchored to the mount: a sibling slug sharing the prefix is not mapped.
    assert "mcp-app" not in await verifier.resolve_resource_ids(f"/app/{slug}x/y", method="POST")


@pytest.mark.parametrize("marker", ["public", "open"])
async def test_projection_serves_the_configured_public_marker(env: _Env, monkeypatch, marker: str):
    # The reserved public marker is served, so a client never hard-codes it — an operator who
    # renames it sees the renamed one.
    monkeypatch.setenv("ACCESS_CONTROL_PUBLIC_RESOURCE_ID", marker)
    reset_all_settings()
    env.pg.add_policy("u1", scopes=["s"])
    result = await build_projection("u1", ["s"], {})
    assert result.public_resource_id == marker
    assert synthetic_full_projection().public_resource_id == marker


async def test_global_tool_door_projects_every_registry_tool(env: _Env):
    # The sync tool-execution door (POST /api/run-tool) is action=fenced (admin-only), so
    # reaching a global tool door projects the whole tool surface. A condition-free ["*"]
    # admin reaches the async submit door and gets every registry tool.
    env.pg.add_policy("admin1", scopes=["*"])
    env.pg.add_route("/api/tool-runs", "tools-run")
    env.routes(("/api/tool-runs", ["POST"]))
    env.tools(["a", "b", "c"])
    with bound_caller_identity("admin1", is_admin=True):
        result = await build_projection("admin1", ["*"], {})
    assert result.tools == ["a", "b", "c"]


async def test_non_admin_projection_omits_a_fenced_route(env: _Env):
    # projection ⊆ gate for the per-tag FENCE term, exercised directly in the projection: a
    # non-admin whose scope AND jq admit a fenced route still has it OMITTED, because
    # the shared level decision hard-fences it exactly as the request gate does. POST
    # /api/run-tool is a REAL fenced route (the resolver reads the live registry, not the
    # monkeypatched candidate list); /api/x is a non-registered control the same caller reaches.
    env.pg.add_policy("u1", scopes=["s"], condition={"content": "true"})  # jq admits everything
    env.pg.add_route("/api/run-tool", "s")
    env.pg.add_route("/api/x", "s")
    env.routes(("/api/run-tool", ["POST"]), ("/api/x", ["GET"]))
    result = await build_projection("u1", ["s"], {})
    projected = {(m, r.path) for r in result.routes for m in r.methods}
    assert ("POST", "/api/run-tool") not in projected  # real fenced route → omitted by the per-tag term
    assert ("GET", "/api/x") in projected  # not a fenced route → reachable (control)


# -- route patterns ----------------------------------------------------------


async def test_route_patterns_scope_and_jq_filtered_no_topology_leak(env: _Env):
    env.pg.add_policy("u1", scopes=["pub-dyn"])
    env.pg.add_route("/api/dyn-open", "pub-dyn", pattern=r"^/api/dyn/\d+$")
    env.pg.add_route("/api/dyn-secret", "hidden", pattern=r"^/api/secret/\d+$")
    result = await build_projection("u1", ["pub-dyn"], {})
    # The covered pattern projects; the uncovered one is NOT leaked (topology-leak pin).
    assert {p.pattern for p in result.route_patterns} == {r"^/api/dyn/\d+$"}
    assert result.route_patterns[0].scope_id == "pub-dyn"


async def test_route_patterns_project_every_row_of_one_pattern_to_a_holder_of_every_scope(env: _Env):
    env.pg.add_policy("one", scopes=["dyn-b"])
    env.pg.add_policy("both", scopes=["dyn-a", "dyn-b"])
    env.pg.add_route("/api/dyn/{id}", "dyn-a", pattern=r"^/api/dyn/[a-z]+$")
    env.pg.add_route("/api/dyn/{name}", "dyn-b", pattern=r"^/api/dyn/[a-z]+$")
    assert (await build_projection("one", ["dyn-b"], {})).route_patterns == []
    both = (await build_projection("both", ["dyn-a", "dyn-b"], {})).route_patterns
    assert [(p.pattern, p.scope_id) for p in both] == [(r"^/api/dyn/[a-z]+$", "dyn-a"), (r"^/api/dyn/[a-z]+$", "dyn-b")]


async def test_route_patterns_serve_the_open_prefix_parsed_from_the_stored_regex(env: _Env):
    env.pg.add_policy("u1", scopes=["dyn"])
    env.pg.add_route("/api/x/{rest}", "dyn", pattern=r"^/api/x/.*$")
    env.pg.add_route("/api/alt/{rest}", "dyn", pattern=r"^/api/(a|b)/.*$")
    result = await build_projection("u1", ["dyn"], {})
    served = {p.pattern: p.open_prefix for p in result.route_patterns}
    assert served == {r"^/api/x/.*$": "/api/x/", r"^/api/(a|b)/.*$": None}


@pytest.mark.parametrize("row", PATTERN_OPEN_PREFIX_VECTORS, ids=lambda row: str(row["pattern"]))
def test_pattern_open_prefix_agrees_with_every_published_vector(row: dict[str, str | None]):
    pattern = row["pattern"]
    assert pattern is not None
    assert pattern_open_prefix(pattern) == row["open_prefix"]


@pytest.mark.parametrize("row", PATH_COVERAGE_VECTORS, ids=lambda row: f"{row['prefix']}|{row['path']}")
def test_under_prefix_agrees_with_every_published_path_coverage_vector(row: dict[str, str | bool]):
    prefix, path = row["prefix"], row["path"]
    assert isinstance(prefix, str)
    assert isinstance(path, str)
    assert under_prefix(path, prefix) is row["covered"]


async def test_templated_route_projects_with_its_methods_beside_its_pattern(env: _Env):
    # A templated registry path projects under its template with the methods admitted on a
    # representative instance; an operator's pattern row over it still projects as a pattern.
    env.pg.add_policy("u1", scopes=["agents-run"])
    env.pg.add_route("/api/agents/dyn", "agents-run", pattern=r"^/api/agents/[^/]+/runs$")
    env.pg.add_route("/api/agents/list", "agents-run")
    env.routes(("/api/agents/{name}/runs", ["POST"]), ("/api/agents/list", ["GET"]))
    result = await build_projection("u1", ["agents-run"], {})
    assert result.routes == [
        RouteEntry(path="/api/agents/list", methods=["GET"]),
        RouteEntry(path="/api/agents/{name}/runs", methods=["POST"]),
    ]
    assert {p.pattern for p in result.route_patterns} == {r"^/api/agents/[^/]+/runs$"}


@pytest.mark.usefixtures("role_holders")
async def test_a_role_holder_sees_the_templated_write_routes_its_grant_admits(env: _Env):
    env.routes(("/api/presets/{name}/versions", ["POST"]), ("/api/presets/{name}", ["DELETE"]))
    editor = await build_projection("ed", ["*"], {})
    assert editor.routes == [
        RouteEntry(path="/api/presets/{name}", methods=["DELETE"]),
        RouteEntry(path="/api/presets/{name}/versions", methods=["POST"]),
    ]
    viewer = await build_projection("vw", ["*"], {})
    assert viewer.routes == []


@pytest.mark.usefixtures("role_holders", "route_registry_restored")
@pytest.mark.parametrize("parameter", ["{name}", "{name:int}", "{name:float}", "{name:uuid}", "{name:path}"])
async def test_a_route_projects_by_its_level_whatever_its_parameter_declares(env: _Env, parameter: str):
    path = f"/api/probe/{parameter}"
    fenced = f"/api/probe-admin/{parameter}"
    commit_generation(
        route_registry, ProbeRoute(path, tags=("tools",)), ProbeRoute(fenced, tags=("tools",), action="fenced")
    )
    env.mp.setattr(projection, "_registry_routes", route_registry.live_routes)
    assert (await build_projection("ed", ["*"], {})).routes == [RouteEntry(path=path, methods=["GET"])]
    env.pg.add_policy("admin1", scopes=["*"])
    with bound_caller_identity("admin1", is_admin=True):
        admin = await build_projection("admin1", ["*"], {})
    assert [route.path for route in admin.routes] == [fenced, path]


@pytest.mark.usefixtures("route_registry_restored")
async def test_a_typed_route_is_probed_on_a_path_its_parameter_admits(env: _Env):
    env.pg.add_policy("u1", scopes=["*"], condition={"content": '.request.path == "/api/probe/0"'})
    commit_generation(route_registry, ProbeRoute("/api/probe/{name:int}"))
    env.mp.setattr(projection, "_registry_routes", route_registry.live_routes)
    result = await build_projection("u1", ["*"], {})
    assert result.routes == [RouteEntry(path="/api/probe/{name:int}", methods=["GET"])]


@pytest.mark.usefixtures("role_holders")
async def test_the_agents_entries_routes_project_for_an_administrator_alone(env: _Env):
    import_module("tai42_skeleton.routers.manifest")
    from tai42_skeleton.access_control.role_gate import reset_route_index

    reset_route_index()
    doors = {
        ("POST", "/api/agents-config/entries"),
        ("DELETE", "/api/agents-config/entries/{title}"),
        ("POST", "/api/tools-config/entries"),
    }
    metas = [meta for meta in route_registry.routes() if any((m, meta.path) in doors for m in meta.methods)]
    assert {(m, meta.path) for meta in metas for m in meta.methods} == doors
    env.mp.setattr(projection, "_registry_routes", lambda: metas)
    editor = await build_projection("ed", ["*"], {})
    assert editor.routes == [RouteEntry(path="/api/tools-config/entries", methods=["POST"])]
    env.pg.add_policy("admin1", scopes=["*"])
    with bound_caller_identity("admin1", is_admin=True):
        admin = await build_projection("admin1", ["*"], {})
    assert admin.routes == [
        RouteEntry(path="/api/agents-config/entries", methods=["POST"]),
        RouteEntry(path="/api/agents-config/entries/{title}", methods=["DELETE"]),
        RouteEntry(path="/api/tools-config/entries", methods=["POST"]),
    ]


@pytest.mark.usefixtures("role_holders")
async def test_the_mcp_tool_pick_write_projects_for_an_administrator_alone_and_its_read_for_everyone(env: _Env):
    env.routes(
        ("/api/mcp-status/{title}/advertised-tools", ["GET"]),
        ("/api/mcp-config/entries/{title}/tool-filter", ["PUT"]),
    )
    read = RouteEntry(path="/api/mcp-status/{title}/advertised-tools", methods=["GET"])
    for user, role in (("ed", "editor"), ("vw", "viewer")):
        assert (await build_projection(user, ["*"], {})).routes == [read], role
    env.pg.add_policy("admin1", scopes=["*"])
    with bound_caller_identity("admin1", is_admin=True):
        admin = await build_projection("admin1", ["*"], {})
    assert admin.routes == [RouteEntry(path="/api/mcp-config/entries/{title}/tool-filter", methods=["PUT"]), read]


async def test_a_templated_route_projects_only_the_methods_the_jq_admits(env: _Env):
    env.pg.add_policy("u1", scopes=["*"], condition={"content": '.request.method == "GET"'})
    env.routes(("/api/presets/{name}", ["GET", "DELETE"]))
    result = await build_projection("u1", ["*"], {})
    assert result.routes == [RouteEntry(path="/api/presets/{name}", methods=["GET"])]


async def test_non_sampleable_pattern_is_excluded_and_logged(env: _Env, caplog):
    env.pg.add_policy("u1", scopes=["s"])
    env.pg.add_route("/api/br", "s", pattern=r"^(a)\1$")  # backreference — no representative
    with caplog.at_level("INFO", logger="tai42_skeleton.access_control.projection"):
        result = await build_projection("u1", ["s"], {})
    assert result.route_patterns == []
    assert "non-sampleable" in caplog.text


@pytest.mark.parametrize(
    ("pattern", "parent"),
    [
        (r"^/api/dyn/[.a-z]+/end$", "/api/dyn/end"),  # the sample holds a lone dot, which the canonical form drops
        (r"^/api/dyn/%41$", "/api/dyn/A"),  # the sample carries an escape, which the canonical form decodes
    ],
)
async def test_a_pattern_whose_sample_is_canonically_another_path_is_excluded_and_logged(
    env: _Env, caplog, pattern: str, parent: str
):
    env.pg.add_policy("u1", scopes=["s"])
    env.pg.add_route(parent, "s")
    env.pg.add_route("/api/dyn/{name}", "hidden", pattern=pattern)
    with caplog.at_level("INFO", logger="tai42_skeleton.access_control.projection"):
        result = await build_projection("u1", ["s"], {})
    assert result.route_patterns == []
    assert f"non-sampleable route pattern {pattern!r}" in caplog.text


async def test_a_pattern_whose_sample_has_no_canonical_form_is_excluded_and_logged(env: _Env, caplog):
    env.pg.add_policy("u1", scopes=["s"])
    env.pg.add_route("/api/any/{name}", "s", pattern=r"^/api/any/[\x00-\x7f]+$")
    env.pg.add_route("/api/dyn/{name}", "s", pattern=r"^/api/dyn/[a-z]+$")
    with caplog.at_level("INFO", logger="tai42_skeleton.access_control.projection"):
        result = await build_projection("u1", ["s"], {})
    assert [p.pattern for p in result.route_patterns] == [r"^/api/dyn/[a-z]+$"]
    assert "non-sampleable" in caplog.text


# -- cache + failure doctrine ------------------------------------------------


async def test_projection_cache_is_version_keyed(env: _Env):
    env.pg.add_policy("u1", scopes=["s"])
    env.pg.add_route("/api/x", "s")
    env.routes(("/api/x", ["GET"]), ("/api/y", ["GET"]), ("/api/z", ["GET"]))
    r1 = await build_projection("u1", ["s"], {})
    assert {r.path for r in r1.routes} == {"/api/x"}
    # A route added + a version bump is visible on the next read (cross-worker miss).
    env.pg.add_route("/api/y", "s")
    await policy_version.bump_policy_version()
    r2 = await build_projection("u1", ["s"], {})
    assert {r.path for r in r2.routes} == {"/api/x", "/api/y"}
    # A store change WITHOUT a bump is NOT reflected — proof the projection is cached.
    env.pg.add_route("/api/z", "s")
    r3 = await build_projection("u1", ["s"], {})
    assert {r.path for r in r3.routes} == {"/api/x", "/api/y"}


async def test_a_tool_made_after_a_warm_projection_shows_at_once(env: _Env):
    env.pg.add_policy("u1", scopes=["s"])
    env.pg.add_route("/api/tool-runs", "s")
    env.routes(("/api/tool-runs", ["POST"]))
    env.tools(["alpha"])
    with bound_caller_identity("u1"):
        assert (await build_projection("u1", ["s"], {})).tools == ["alpha"]
        env.tools(["alpha", "beta"])
        assert (await build_projection("u1", ["s"], {})).tools == ["alpha", "beta"]


@pytest.mark.parametrize("through", ["door", "mount"])
async def test_a_preset_shared_or_unshared_after_a_warm_projection_counts_at_once(env: _Env, through: str):
    from tai42_skeleton.app import instance

    usable: set[str] = set()

    async def usable_preset_names() -> set[str]:
        return set(usable)

    env.mp.setattr("tai42_skeleton.presets.usable.usable_preset_names", usable_preset_names)
    env.mp.setattr(instance.app.preset_manager, "preset_origin", lambda name: name if name == "saved" else None)
    env.pg.add_policy("u1", scopes=["s"])
    if through == "door":
        env.pg.add_route("/api/tool-runs", "s")
        env.routes(("/api/tool-runs", ["POST"]))
        env.tools(["plain", "saved"])
    else:
        env.pg.add_route(sub_mcp_mount_url("relay"), "s")
        env.sub_mcp({"relay": SimpleNamespace(tools=["plain", "saved"], transport="http")})
    with bound_caller_identity("u1"):
        assert (await build_projection("u1", ["s"], {})).tools == ["plain"]
        usable.add("saved")
        assert (await build_projection("u1", ["s"], {})).tools == ["plain", "saved"]
        usable.clear()
        assert (await build_projection("u1", ["s"], {})).tools == ["plain"]


async def test_sub_mcp_restore_invalidates_a_warm_projection(env: _Env, bound_app):
    # A backup restore of the sub-MCP section adds a mount through the sub-MCP write
    # chokepoint, whose wired listener invalidates the policy cache: the next projection
    # reads the restored mount instead of the warm one.

    from tai42_skeleton.app.build import _invalidate_policy_cache
    from tai42_skeleton.backup.sections import _import_sub_mcp
    from tai42_skeleton.sub_mcp import service as sub_mcp_service
    from tai42_skeleton.sub_mcp import store as sub_mcp_store

    class _Router:
        def __init__(self) -> None:
            self.routes: dict = {}

        async def bind_route(self, slug, tools, transport="http"):
            self.routes[slug] = SimpleNamespace(tools=tools, transport=transport)

    env.mp.setattr(sub_mcp_store, "_IN_MEMORY_STORE", sub_mcp_store.InMemorySubMcpStore())
    env.mp.setattr(projection, "_sub_mcp_routes", sub_mcp_store.get_sub_mcp_store().list_routes)
    env.mp.setattr(bound_app, "sub_app", SimpleNamespace(mcp_sub_app_router=_Router()), raising=False)
    env.mp.setattr(sub_mcp_service, "_mount_change_listeners", [])
    sub_mcp_service.on_mount_changed(_invalidate_policy_cache)

    env.pg.add_policy("u1", scopes=["mcp-app"])
    env.pg.add_route(sub_mcp_mount_url("relay"), "mcp-app")
    warm = await build_projection("u1", ["mcp-app"], {})
    assert warm.sub_mcp == []

    report = await _import_sub_mcp({"relay": {"tools": ["t1"], "transport": "http"}})
    assert report.created == 1

    fresh = await build_projection("u1", ["mcp-app"], {})
    assert [e.slug for e in fresh.sub_mcp] == ["relay"]


async def test_store_error_raises_never_a_partial_projection(env: _Env):
    env.pg.add_policy("u1", scopes=["s"])
    env.pg.add_route("/api/x", "s")
    env.routes(("/api/x", ["GET"]))
    env.pg.fault = ("SELECT scope_id FROM access_control_routes WHERE url", RuntimeError("pg down"))
    with pytest.raises(RuntimeError, match="pg down"):
        await build_projection("u1", ["s"], {})


def test_synthetic_full_projection_is_total_with_derived_mintable(env: _Env):
    result = projection.synthetic_full_projection()
    assert result.user_id == "deployment"
    assert result.admin is True
    assert result.scopes == ["*"]
    assert result.routes == []
    assert result.tools == []
    assert result.mintable is True  # derived from the (mint-capable) redis provider


# -- the core property pin: projection ⊆ gate, both directions ---------------


async def _gate_oracle(
    settings, user_id: str, effective_scopes: list[str], claims: dict, path: str, method: str
) -> bool:
    """An INDEPENDENT re-implementation of the gate decision (resolution + coverage +
    the any-authenticated reach + the backend's two-pass jq), used to cross-check the projection."""
    verifier = AccessControlVerifier(settings, providers=[])
    enforcer = PolicyEnforcer(settings)
    scope_set = set(effective_scopes)
    # A route declaring ``any_authenticated`` is admitted BEFORE resolution, mirroring the
    # middleware/product order, so one that ALSO carries a route row bound to an uncovered
    # scope is still admitted (the declaration wins) rather than falling through to a
    # coverage test. Read straight off the registry's own match, not the guard's lookup.
    declared = route_registry.match(path, method)
    if declared is not None and declared.any_authenticated:
        reachable = True
    else:
        ids = await verifier.resolve_resource_ids(path)
        if ids:
            public = settings.public_resource_id
            if set(ids) == {public}:
                reachable = True
            else:
                protected = [rid for rid in ids if rid != public]
                reachable = "*" in scope_set or all(rid in scope_set for rid in protected)
        else:
            reachable = False
    if not reachable:
        return False

    policy = await enforcer.get_policy(user_id)
    owner = claims.get(OWNER_USER_ID_CLAIM)
    owner_policy = await enforcer.get_policy(owner) if owner is not None else None
    live_ctx = await enforcer.get_live_context(user_id)
    owner_live_ctx = await enforcer.get_live_context(owner) if owner is not None else {}
    route = resolve_route_meta(path, method)
    request = {"method": method, "path": path, "self_service": route is not None and route.self_service}
    try:
        async with bound_view(user_id if owner is None else owner):
            await enforcer.enforce(
                JqAuthContext(
                    sub=user_id,
                    scopes=list(effective_scopes),
                    identity=claims,
                    policy=policy.policy_data,
                    context=live_ctx,
                    request=request,
                    system={"time": 0},
                ).model_dump(),
                RenderedCondition(
                    (policy.condition.content or "") if policy.condition is not None else "",
                    configured=policy.condition is not None,
                ),
            )
            if owner_policy is not None and owner_policy.condition is not None:
                await enforcer.enforce(
                    JqAuthContext(
                        sub=user_id,
                        scopes=list(owner_policy.scopes),
                        identity=claims,
                        policy=owner_policy.policy_data,
                        context=owner_live_ctx,
                        request=request,
                        system={"time": 0},
                    ).model_dump(),
                    RenderedCondition(owner_policy.condition.content or "", configured=True),
                )
    except AuthenticationError:
        return False
    return True


async def test_projection_equals_gate_across_identity_matrix(env: _Env):
    # A matrix of synthetic policies exercising EVERY jq branch cross-checked against the
    # independent oracle: a single-pass condition-bearing caller (editor), a condition-free
    # admin (the total branch), and an owned key whose OWNER carries a path-fencing
    # condition (the two-pass owner branch).
    settings = access_control_settings()
    env.pg.add_principal("owner1", kind="human", display_name="Owner One")
    env.pg.add_policy("editor1", scopes=["*"], condition={"content": EDITOR_JQ})
    env.pg.add_policy("admin1", scopes=["*"])
    env.pg.add_policy("key1", scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    env.pg.add_policy("owner1", scopes=["tools", "other"], condition={"content": '.request.path == "/api/tools"'})
    env.pg.add_route("/api/auth/scopes", "auth-api")
    env.pg.add_route("/api/tools", "tools")
    env.pg.add_route("/api/other", "other")
    env.routes(
        ("/api/auth/me", ["GET"]),
        ("/api/auth/scopes", ["GET", "POST"]),
        ("/api/tools", ["GET", "POST"]),
        ("/api/other", ["GET"]),
        ("/api/nope", ["GET"]),  # unmapped, not carved — denied for everyone
    )
    candidates = [
        ("/api/auth/me", "GET"),
        ("/api/auth/scopes", "GET"),
        ("/api/auth/scopes", "POST"),
        ("/api/tools", "GET"),
        ("/api/tools", "POST"),
        ("/api/other", "GET"),
        ("/api/nope", "GET"),
    ]
    identities = [
        ("editor1", ["*"], {}),
        ("admin1", ["*"], {}),
        ("key1", ["tools", "other"], {OWNER_USER_ID_CLAIM: "owner1"}),
    ]
    for user_id, scopes, claims in identities:
        result = await build_projection(user_id, scopes, claims)
        projected = {(m, r.path) for r in result.routes for m in r.methods}
        for path, method in candidates:
            admitted = await _gate_oracle(settings, user_id, scopes, claims, path, method)
            assert ((method, path) in projected) is admitted, (user_id, method, path)


async def test_any_authenticated_wins_over_route_row_bound_to_uncovered_scope(env: _Env):
    # ``GET /api/auth/me`` declares ``any_authenticated``. Even when it ALSO carries a route
    # row bound to a scope the caller does NOT cover, the declaration is read BEFORE
    # resolution (exactly as the middleware does), so the path is STILL projected — the
    # declaration wins over the uncovered coverage test it would otherwise fall through to.
    settings = access_control_settings()
    env.pg.add_policy("u1", scopes=["unrelated"])
    env.pg.add_route("/api/auth/me", "admin-only-scope")  # a scope u1 does NOT cover
    env.routes(("/api/auth/me", ["GET"]))
    result = await build_projection("u1", ["unrelated"], {})
    projected = {(m, r.path) for r in result.routes for m in r.methods}
    assert ("GET", "/api/auth/me") in projected
    # The independent oracle agrees: the declaration wins over the uncovered route row.
    assert await _gate_oracle(settings, "u1", ["unrelated"], {}, "/api/auth/me", "GET") is True


async def test_projection_uses_original_scope_order_like_the_gate(env: _Env):
    # An order-sensitive condition: the backend evaluates jq against the ORIGINAL scope
    # order, so the projection must too — the sorted cache key must not leak into jq or an
    # order-sensitive fence would diverge (an OVER/under-grant). ``.scopes[0]`` reads the
    # first scope: original order has "tools" first (admit), a sorted order would put
    # "other" first (a wrong deny).
    settings = access_control_settings()
    env.pg.add_policy("u1", scopes=["*"], condition={"content": '.scopes[0] == "tools"'})
    env.pg.add_route("/api/tools", "tools")
    env.routes(("/api/tools", ["GET"]))
    scopes = ["tools", "other"]
    result = await build_projection("u1", scopes, {})
    projected = {(m, r.path) for r in result.routes for m in r.methods}
    admitted = await _gate_oracle(settings, "u1", scopes, {}, "/api/tools", "GET")
    assert admitted is True  # the gate admits under the original order
    assert ("GET", "/api/tools") in projected  # the projection matches the gate, not sorted


async def test_jq_infra_fault_during_build_propagates_and_gate_fails_closed(env: _Env):
    # A condition that raises at EVALUATION (a path string cannot be a number) is an
    # INFRASTRUCTURE fault, NOT a policy deny.
    settings = access_control_settings()
    env.pg.add_policy("u1", scopes=["*"], condition={"content": ".request.path | tonumber"})
    env.pg.add_route("/api/tools", "tools")
    env.routes(("/api/tools", ["GET"]))
    # (a) The build PROPAGATES it loudly — never a silently-shrunk 200 projection with the
    # route dropped as if the policy had denied it.
    with pytest.raises(policy_module.PolicyEvaluationError):
        await build_projection("u1", ["*"], {})
    # (b) The runtime gate keeps failing closed on the SAME fault: enforce raises a plain
    # ``Exception`` subclass (not an allow), which backend/authz catch via ``except
    # Exception`` and turn into a deny — unchanged, no new 500 and no security regression.
    enforcer = PolicyEnforcer(settings)
    ctx = JqAuthContext(
        sub="u1",
        scopes=["*"],
        identity={},
        policy={},
        context={},
        request={"method": "GET", "path": "/api/tools"},
        system={"time": 0},
    ).model_dump()
    async with bound_view("u1"):
        with pytest.raises(policy_module.PolicyEvaluationError):
            await enforcer.enforce(ctx, RenderedCondition(".request.path | tonumber", configured=True))
    assert issubclass(policy_module.PolicyEvaluationError, Exception)


async def test_projected_pattern_is_admitted_by_the_gate(env: _Env):
    # Patterns are IN the property: a projected pattern's representative path is gate-
    # admitted; an excluded (uncovered) pattern's representative path is gate-denied.
    settings = access_control_settings()
    env.pg.add_policy("u1", scopes=["pub-dyn"])
    env.pg.add_route("/api/dyn-open", "pub-dyn", pattern=r"^/api/dyn/\d+$")
    env.pg.add_route("/api/dyn-secret", "hidden", pattern=r"^/api/secret/\d+$")
    result = await build_projection("u1", ["pub-dyn"], {})
    projected = {p.pattern for p in result.route_patterns}
    assert projected == {r"^/api/dyn/\d+$"}
    assert await _gate_oracle(settings, "u1", ["pub-dyn"], {}, "/api/dyn/1", "GET") is True
    assert await _gate_oracle(settings, "u1", ["pub-dyn"], {}, "/api/secret/1", "GET") is False


# -- the storage and templates grant reach -------------------------------------

_REACH_DOORS = [
    ("/api/storage", "GET"),
    ("/api/storage/resources", "GET"),
    ("/api/storage/entries/{resource_id:path}", "GET"),
    ("/api/templates", "GET"),
    ("/api/template", "POST"),
]

_REACH = {
    ("storage", "read"): {
        "/api/storage",
        "/api/storage/resources",
        "/api/storage/entries/{resource_id:path}",
    },
    ("storage", "write"): {
        "/api/storage",
        "/api/storage/resources",
        "/api/storage/entries/{resource_id:path}",
    },
    ("templates", "read"): {"/api/storage", "/api/templates"},
    ("templates", "write"): {"/api/storage", "/api/templates", "/api/template"},
}


@pytest.mark.parametrize(("tag", "level"), list(_REACH), ids=lambda value: str(value))
async def test_a_storage_or_templates_grant_reaches_its_row_of_doors(env: _Env, tag: str, level: str):
    import_module("tai42_skeleton.routers.storage")

    import_module("tai42_skeleton.routers.storage_presence")
    import_module("tai42_skeleton.routers.templates")
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
    from tai42_skeleton.access_control.role_gate import reset_route_index

    async def _grants(role_name: str, version: int) -> dict[str, str]:
        return {tag: level}

    env.mp.setattr(role_grants_module, "resolve_role_grants", _grants)
    reset_route_index()
    metas = [
        meta for meta in route_registry.routes() if any(meta.path == p and m in meta.methods for p, m in _REACH_DOORS)
    ]
    assert sorted((meta.path, method) for meta in metas for method in meta.methods) == sorted(_REACH_DOORS)
    env.mp.setattr(projection, "_registry_routes", lambda: metas)
    env.pg.add_policy("u1", scopes=["*"], condition={"content": "true"}, policy_data={ROLE_POINTER_KEY: "custom"})
    result = await build_projection("u1", ["*"], {})
    assert {entry.path for entry in result.routes} == _REACH[(tag, level)]


async def test_a_role_granting_hooks_and_not_doors_projects_the_door_registry(env: _Env):
    import_module("tai42_skeleton.routers.doors")
    import_module("tai42_skeleton.routers.hooks")
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
    from tai42_skeleton.access_control.role_gate import reset_route_index

    async def _grants(role_name: str, version: int) -> dict[str, str]:
        return {"hooks": "read"}

    env.mp.setattr(role_grants_module, "resolve_role_grants", _grants)
    reset_route_index()
    reads = {"/api/doors", "/api/hooks"}
    metas = [meta for meta in route_registry.routes() if meta.path in reads and "GET" in meta.methods]
    assert {meta.path for meta in metas} == reads
    env.mp.setattr(projection, "_registry_routes", lambda: metas)
    env.pg.add_policy("u1", scopes=["*"], condition={"content": "true"}, policy_data={ROLE_POINTER_KEY: "custom"})
    result = await build_projection("u1", ["*"], {})
    assert {entry.path for entry in result.routes} == reads


@pytest.mark.usefixtures("route_registry_restored")
def test_the_projection_walks_the_api_routes_the_committed_generation_serves() -> None:
    # A reload dropped a route: the map keeps it, the projection's walk leaves it out.
    from tai42_skeleton.access_control import projection
    from tai42_skeleton.app.route_registry.registry import route_registry

    commit_generation(route_registry, ProbeRoute("/api/probe-kept"), ProbeRoute("/api/probe-dropped"))
    commit_generation(route_registry, ProbeRoute("/api/probe-kept"), ProbeRoute("/probe-outside-api"))

    assert any(meta.path == "/api/probe-dropped" for meta in route_registry.routes())
    assert [meta.path for meta in projection._registry_routes()] == ["/api/probe-kept"]
