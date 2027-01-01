"""What a role takes from its base tier — the jq ceiling and the grant map — and the seeded roles.

The ceilings are constants that name no route. A self-service route opens under them by its own
declaration: the gate resolves a request's route and hands its ``self_service`` declaration to
the condition as ``.request.self_service``, so a route is open while it is served and declares
itself so, whoever ships it.

A role stored with no grant map of its own serves one derived from the committed route generation
(:func:`served_grants`): a feature area joins it when its routes are committed and leaves it
when they are not. A role stored with a map serves that map.

**The seeded roles carry ``"*"`` scopes and differ by their base-tier jq + base tier's level:**
``"*"`` is the universal scope — it covers every registered route, including one the
operator mapped to no row (the verifier's declared-protection tier resolves such a route
to ``"*"``), so a role-holder reaches the surface on a fresh deployment while a scoped key
still needs an operator row. The roles therefore need no route-table surgery and work on
any deployment; a seeded scope re-mapping of the route table would instead break every
existing scoped key.

- ``admin``: unconditional ``["*"]``, ``allow_all`` — full control including
  access-control administration. Its per-tag pass is SKIPPED at enforcement; it is
  reserved, permanent, and un-lockable.
- ``editor``: ``["*"]`` under :data:`EDITOR_JQ` (the ``/api/auth`` control-plane gate, open to
  self-service requests), stored with no map: ``write`` on every grantable feature tag — everything
  EXCEPT the admin-only fence and the access-control admin area.
- ``viewer``: ``["*"]`` under :data:`VIEWER_JQ` (the same gate under a read-only ceiling), stored
  with no map: ``read`` on every grantable feature tag — read-only plus the state-changing
  self-service routes.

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
from collections.abc import Iterable, Mapping
from typing import Any, cast

from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control.role_gate import RoleGrants, role_reach
from tai42_skeleton.access_control.roles import EDITOR_ROLE, StoredRole, role_store
from tai42_skeleton.app.route_registry.generation_view import GenerationView
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.route_action import method_to_action
from tai42_skeleton.routers.paths import AUTH_API_PREFIX

# The methods a viewer's read-only ceiling admits on any surface.
_READ_METHODS = ("GET", "HEAD", "OPTIONS")

# A request outside ``/api/auth``, the control-plane prefix
# :func:`~tai42_skeleton.access_control.role_gate.role_reach` reads too.
_OUTSIDE_CONTROL_PLANE = f"((.request.path | test({json.dumps(f'^{re.escape(AUTH_API_PREFIX)}(/|$)')})) | not)"

# ``== true``: an absent or non-boolean declaration admits nothing.
_SELF_SERVICE = "(.request.self_service == true)"

# The editor base-tier jq ceiling. The admin-only mutation fence is the route action-class
# (enforced in code), not composed in either ceiling.
EDITOR_JQ = f"({_OUTSIDE_CONTROL_PLANE} or {_SELF_SERVICE})"

# The viewer base-tier jq ceiling: a viewer's state-changing calls are self-service ones alone.
VIEWER_JQ = (
    f"(((.request.method | IN({','.join(json.dumps(method) for method in _READ_METHODS)})) or {_SELF_SERVICE}) "
    f"and {EDITOR_JQ})"
)

# The level a base tier gives every grantable feature tag to a role that holds no map of its own.
_TIER_LEVEL = {"editor": "write", "viewer": "read"}


def _grantable_feature_tags_of(routes: Iterable[RouteMetadata]) -> frozenset[str]:
    """Every feature-group tag of ``routes`` carrying at least one route a role's per-tag level opens.

    A tag whose routes are all admin-only (fenced/secret, or control-plane routes the base
    tier reserves) or self-service (every role keeps them without a level) or public
    (answered without a login) never appears here.
    """
    return frozenset(tag for meta in routes if role_reach(meta) == "level" for tag in meta.tags)


def _open_read_feature_tags_of(routes: Iterable[RouteMetadata]) -> frozenset[str]:
    """Every feature-group tag of ``routes`` that carries a read and whose every read is self-service.

    A read an admin alone reaches, or one a role's level opens, keeps its tag out.
    """
    opens: dict[str, bool] = {}
    for meta in routes:
        if any(method_to_action(method) == "read" for method in meta.methods):
            self_service = role_reach(meta) == "self_service"
            for tag in meta.tags:
                opens[tag] = opens.get(tag, True) and self_service
    return frozenset(tag for tag, is_open in opens.items() if is_open)


def _tier_grants_of(routes: Iterable[RouteMetadata]) -> dict[str, RoleGrants]:
    """Per base tier of ``_TIER_LEVEL``, the grant map giving its level to every grantable tag of ``routes``."""
    grantable = sorted(_grantable_feature_tags_of(routes))
    return {tier: dict.fromkeys(grantable, level) for tier, level in _TIER_LEVEL.items()}


# The grantable tags, the tags whose every read is self-service and the tiers' grant maps of the
# committed generation — the routes the epoch serves — which every request-time reader takes.
_served_grantable_feature_tags: GenerationView[frozenset[str]] = GenerationView(
    route_registry, _grantable_feature_tags_of
)
_served_open_read_feature_tags: GenerationView[frozenset[str]] = GenerationView(
    route_registry, _open_read_feature_tags_of
)
_served_tier_grants: GenerationView[dict[str, RoleGrants]] = GenerationView(route_registry, _tier_grants_of)


def grantable_feature_tags() -> frozenset[str]:
    """The tags a role's per-tag level can open on the committed generation."""
    return _served_grantable_feature_tags.current()


def open_read_feature_tags() -> frozenset[str]:
    """The tags whose every read on the committed generation is open to everyone signed in, whatever the role."""
    return _served_open_read_feature_tags.current()


def served_grants(role: StoredRole) -> RoleGrants:
    """The grant map ``role`` serves: its own, else its base tier's level on every grantable tag now served.

    A role with no map of its own on a tier that gives no level raises ``ValueError``. The map is
    shared between callers: read it, never write it.
    """
    if role.grants is not None:
        return cast("RoleGrants", role.grants)
    if role.base_tier not in _TIER_LEVEL:
        raise ValueError(
            f"role {role.name!r} holds no grant map and its base tier {role.base_tier!r} gives no level; "
            f"a role without a map needs one of {sorted(_TIER_LEVEL)}"
        )
    return _served_tier_grants.current()[role.base_tier]


def served_role_body(body: Mapping[str, Any]) -> dict[str, Any]:
    """The stored role ``body`` as the API answers it: a ``RoleDefinition`` dump holding the map the role serves."""
    return {**body, "grants": dict(served_grants(StoredRole(**body)))}


def _seeded_roles() -> list[dict[str, Any]]:
    """The default role bodies (``StoredRole`` dumps).

    ``editor``/``viewer`` are stored with no grant map, so a new grantable feature area joins
    their reach automatically; the bulk-secret reads are ``action=secret`` (fenced) so they never
    appear in any grant map.
    """
    return [
        StoredRole(
            name="admin",
            description="Full control, including access-control management.",
            allow_all=True,
            grants={},
            condition=None,
        ).model_dump(),
        StoredRole(
            name=EDITOR_ROLE,
            description="Everything except access-control administration; may manage own API keys.",
            base_tier="editor",
            grants=None,
            condition=TemplatedText(content=EDITOR_JQ),
        ).model_dump(),
        StoredRole(
            name="viewer",
            description="Read-only, plus login/logout and own-key management.",
            base_tier="viewer",
            grants=None,
            condition=TemplatedText(content=VIEWER_JQ),
        ).model_dump(),
    ]


async def seed_default_roles() -> None:
    """Seed the default admin/editor/viewer roles, idempotent create-only.

    An operator-edited role is never overwritten by a re-seed.
    """
    store = role_store()
    for body in _seeded_roles():
        await store.seed(body["name"], body)
