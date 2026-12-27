"""The base-tier ceilings and the grant map a role takes from the served route surface; the seeded roles.

Both are read off the registered routes — a route's ``self_service`` declaration and its reach —
so the platform names no route here. Request-time readers take the committed generation; the
seed takes the generation the boot commits.

**The seeded roles carry ``"*"`` scopes and differ by their base-tier jq + grant map:**
``"*"`` is the universal scope — it covers every registered route, including one the
operator mapped to no row (the verifier's declared-protection tier resolves such a route
to ``"*"``), so a role-holder reaches the surface on a fresh deployment while a scoped key
still needs an operator row. The roles therefore need no route-table surgery and work on
any deployment; a seeded scope re-mapping of the route table would instead break every
existing scoped key. The base-tier jq carries ``.request.method``/``.request.path``.

- ``admin``: unconditional ``["*"]``, ``allow_all`` — full control including
  access-control administration. Its per-tag pass is SKIPPED at enforcement; it is
  reserved, permanent, and un-lockable.
- ``editor``: ``["*"]`` under :func:`editor_jq` (the ``/api/auth`` control-plane gate with
  self-service carve-ins), with ``write`` on every grantable feature tag — everything
  EXCEPT the admin-only fence and the access-control admin area, every route that declares
  ``self_service=True`` carved back in on the methods it serves.
- ``viewer``: ``["*"]`` under :func:`viewer_jq` (the viewer read-only ceiling), with ``read``
  on every grantable feature tag — read-only plus the state-changing self-service routes.

The base-tier jq is BUILT per deployment from the registered routes' ``self_service``
declarations (core and plugin alike), so the platform names no route in it. Seeding is
create-only: a store seeded earlier keeps its text, built from the self-service routes
registered when it was seeded; a self-service route registered since is not carved in.

No ``/api/login`` clause exists in either base-tier string: a public route resolves to the
public resource id before any jq evaluates, so a login-namespace carve-out would be dead text.

A self-service route that is ``secret``/``fenced`` (the policy-administration routes
``/api/auth/api-keys/{user_id}/policy/versions`` and ``.../policy/rollback``) is still
enforced ADMIN-ONLY by its action class: a non-admin editor/viewer is denied there
regardless of this jq, so it can never read another user's policy history nor roll an
enforced policy back to a prior version.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from typing import Any

from tai42_contract.access_control.models import RoleDefinition
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control.path_canon import canonicalize_path
from tai42_skeleton.access_control.role_gate import role_reach, route_template_regex, served_methods
from tai42_skeleton.access_control.roles import EDITOR_ROLE, role_store
from tai42_skeleton.app.route_registry import GenerationView, RouteMetadata, route_registry
from tai42_skeleton.routers.paths import AUTH_API_PREFIX

# The platform-owned control-plane ceiling clause: everything OUTSIDE ``/api/auth`` (the
# control-plane boundary the seed fences, not a route; the one prefix
# :func:`~tai42_skeleton.access_control.role_gate.role_reach` reads too). Every caller self-service surface
# under it is carved back in from its route's ``self_service`` declaration (see
# :func:`_self_service_route_clauses`), so the platform names no route here — its own or a
# provider's. The admin-only mutation fence is the route action-class (enforced in code), not
# composed here.
_EDITOR_FIXED_CARVE = f"((.request.path | test({json.dumps(f'^{re.escape(AUTH_API_PREFIX)}(/|$)')})) | not)"

# The methods a viewer's read-only ceiling admits on any surface.
_READ_METHODS = ("GET", "HEAD", "OPTIONS")


# A self-service route: its canonical path (a templated route keeps its template) and its served methods.
SelfServiceRoute = tuple[str, frozenset[str]]


def _self_service_routes_of(routes: Iterable[RouteMetadata]) -> tuple[SelfServiceRoute, ...]:
    """Every route of ``routes`` that DECLARES itself a caller self-service surface, with its served methods.

    Sorted ``(canonical path, served methods)`` pairs for every route registered with
    ``self_service=True``, core or plugin. A templated route keeps its template; the carve-in
    matches it as one.
    """
    declared = {(canonicalize_path(meta.path), served_methods(meta)) for meta in routes if meta.self_service}
    return tuple(sorted(declared, key=lambda route: (route[0], sorted(route[1]))))


def _grantable_feature_tags_of(routes: Iterable[RouteMetadata]) -> frozenset[str]:
    """Every feature-group tag of ``routes`` carrying at least one route a role's per-tag level opens.

    A tag whose routes are all admin-only (fenced/secret, or control-plane routes the base
    tier reserves) or self-service (every role keeps them without a level) or public
    (answered without a login) never appears here.
    """
    return frozenset(tag for meta in routes if role_reach(meta) == "level" for tag in meta.tags)


# The self-service routes and the grantable tags of the committed generation — the routes the
# epoch serves — which every request-time reader takes.
_served_self_service_routes: GenerationView[tuple[SelfServiceRoute, ...]] = GenerationView(
    route_registry, _self_service_routes_of
)
_served_grantable_feature_tags: GenerationView[frozenset[str]] = GenerationView(
    route_registry, _grantable_feature_tags_of
)


def self_service_routes() -> tuple[SelfServiceRoute, ...]:
    """The self-service routes of the committed generation, derived exactly as :func:`grantable_feature_tags`."""
    return _served_self_service_routes.current()


def grantable_feature_tags() -> frozenset[str]:
    """The tags a role's per-tag level can open on the committed generation."""
    return _served_grantable_feature_tags.current()


def _self_service_clauses(self_service: Sequence[SelfServiceRoute]) -> list[str]:
    """One jq clause per distinct served-method set, admitting every self-service route serving it.

    Routes serving the same methods share one clause: those methods, and the request path
    matching one anchored alternation of the routes' paths (a concrete path literally, a
    templated one by its template). A string literal is one token whatever its length, so the
    ceiling's size grows with the number of distinct method sets, not of routes, and stays
    inside the token-free scan's allowance a runs_as bind runs over the role condition.
    """
    groups: dict[frozenset[str], list[str]] = {}
    for path, methods in self_service:
        body = route_template_regex(path).pattern[1:-1] if "{" in path else re.escape(path)
        groups.setdefault(methods, []).append(body)
    clauses = []
    for methods in sorted(groups, key=sorted):
        method_set = ",".join(json.dumps(method) for method in sorted(methods))
        alternation = json.dumps(f"^(?:{'|'.join(sorted(groups[methods]))})$")
        clauses.append(f"((.request.method | IN({method_set})) and (.request.path | test({alternation})))")
    return clauses


def _self_service_route_clauses(self_service: Sequence[SelfServiceRoute]) -> str:
    """The jq ``or``-clauses carving every declared self-service route into the ceiling.

    Each admits a route's served methods on its path (a templated route matched by its
    template). Returns ``""`` when no route declares itself self-service, leaving the ceiling
    to the platform-owned clause alone.
    """
    return "".join(f" or {clause}" for clause in _self_service_clauses(self_service))


def _viewer_write_clauses(self_service: Sequence[SelfServiceRoute]) -> str:
    """The self-service clauses whose methods include a state-changing one — a viewer's only writes.

    ``"false"`` when no self-service route serves one.
    """
    clauses = [
        clause
        for clause, methods in zip(_self_service_clauses(self_service), _method_sets(self_service), strict=True)
        if any(method not in _READ_METHODS for method in methods)
    ]
    return " or ".join(clauses) if clauses else "false"


def _method_sets(self_service: Sequence[SelfServiceRoute]) -> list[frozenset[str]]:
    """The distinct served-method sets of the self-service routes, in :func:`_self_service_clauses` order."""
    return sorted({methods for _path, methods in self_service}, key=sorted)


def _editor_jq_of(self_service: Sequence[SelfServiceRoute]) -> str:
    return f"({_EDITOR_FIXED_CARVE}{_self_service_route_clauses(self_service)})"


def _viewer_jq_of(self_service: Sequence[SelfServiceRoute]) -> str:
    read_methods = f"(.request.method | IN({','.join(json.dumps(m) for m in _READ_METHODS)}))"
    return (
        f"((({_viewer_write_clauses(self_service)}) or {read_methods}) "
        f"and ({_EDITOR_FIXED_CARVE}{_self_service_route_clauses(self_service)}))"
    )


def editor_jq() -> str:
    """The editor base-tier jq ceiling: everything outside ``/api/auth`` plus every declared self-service route."""
    return _editor_jq_of(self_service_routes())


def viewer_jq() -> str:
    """The viewer base-tier jq ceiling.

    Read-only methods OR a declared self-service route serving a state-changing method
    (first conjunct), intersected with the editor control-plane ceiling (second conjunct), so
    a viewer's state-changing calls are confined to the self-service surfaces. The admin-only
    mutation fence is the route action-class (enforced in code), not composed here.
    """
    return _viewer_jq_of(self_service_routes())


def _seeded_roles() -> list[dict[str, Any]]:
    """The default role bodies (``RoleDefinition`` dumps).

    ``editor``/``viewer`` derive their grant maps and ceilings from the generation being built —
    the routes the boot commits — so a new grantable feature area joins the default reach
    automatically; the bulk-secret reads are ``action=secret`` (fenced) so they never appear in
    any grant map.
    """
    routes = route_registry.pending_routes()
    grantable = sorted(_grantable_feature_tags_of(routes))
    self_service = _self_service_routes_of(routes)
    return [
        RoleDefinition(
            name="admin",
            description="Full control, including access-control management.",
            allow_all=True,
            grants={},
            condition=None,
        ).model_dump(),
        RoleDefinition(
            name=EDITOR_ROLE,
            description="Everything except access-control administration; may manage own API keys.",
            base_tier="editor",
            grants=dict.fromkeys(grantable, "write"),
            condition=TemplatedText(content=_editor_jq_of(self_service)),
        ).model_dump(),
        RoleDefinition(
            name="viewer",
            description="Read-only, plus login/logout and own-key management.",
            base_tier="viewer",
            grants=dict.fromkeys(grantable, "read"),
            condition=TemplatedText(content=_viewer_jq_of(self_service)),
        ).model_dump(),
    ]


async def seed_default_roles() -> None:
    """Seed the default admin/editor/viewer roles, idempotent create-only.

    An operator-edited role is never overwritten by a re-seed.
    """
    store = role_store()
    for body in _seeded_roles():
        await store.seed(body["name"], body)
