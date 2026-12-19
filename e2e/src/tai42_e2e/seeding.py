"""Access-control rows written straight into a stack's stores: the owner principal and its keys in the setup-door
shape, the per-stack route -> scope tables the seeded root authorizes against, and the mid-test rewrites of a key's
mint or a principal's ``disabled`` marker.

A stack's root key and its route tables are seeded before the stack is up (readiness itself needs a token), and the
browser-e2e runner needs a PINNED raw key, so the setup door cannot be the seed path; the seeds write the rows the setup
door plus a mint would produce, those of a further principal or key on a booted stack. The rewrites run on a live stack
and bump the policy version its workers cache under. Both the pytest suite and the standalone
``tai42-e2e-studio-stack`` console runner drive this one implementation.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

import redis
from psycopg.types.json import Json, Jsonb
from tai42_contract.access_control import DISABLED_CLAIM, KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.topology import Infra, StackResources

#: The principal the bridge stack's seeded root key belongs to.
BRIDGE_OWNER = "bridge-owner"


def seed_owner_and_key(
    infra: Infra,
    resources: StackResources,
    *,
    owner_id: str,
    key_id: str,
    scopes: Sequence[str],
    raw: str | None = None,
) -> str:
    """Seed an owner principal and its first key exactly as the setup door mints them.

    The stack is not up yet (readiness itself needs the token) and the browser-e2e
    runner needs a PINNED raw key, so the setup door cannot be the seed path; instead
    this writes the four rows the setup door + a mint produce directly into the stores:

    1. the owner principal (``kind='human'``, ``created_by=NULL``) — the top-level
       principal every key belongs to;
    2. the owner's own admin policy (``scopes=['*']``, no condition, no role pointer),
       the shape ``roles.apply_role(owner, 'admin')`` writes for the allow_all admin role;
    3. the key's policy row carrying the two server-owned claims a mint stamps into
       ``policy_data`` — a fresh key fingerprint and the owner claim;
    4. the key's identity record with the owner claim (delegated to the identity
       variant, whose wire format is the provider's own storage).

    ``raw`` pins the token; left unset it is minted. Returns the raw ``sk-...`` token
    the caller authenticates with. The seeded key is a full admin: its ``*`` scopes
    intersect the owner's ``*`` with no condition on either side. Calling this twice with
    the same ``owner_id`` and different ``key_id`` gives one owner several keys.
    """
    raw = raw if raw is not None else f"sk-{secrets.token_urlsafe(32)}"
    hashed = hashlib.sha256(raw.encode()).hexdigest()
    scope_list = list(scopes)

    infra.variants.identity.seed_identity(infra, resources, user_id=key_id, hashed=hashed, owner_user_id=owner_id)

    key_policy_data = {KEY_FINGERPRINT_CLAIM: uuid.uuid4().hex, OWNER_USER_ID_CLAIM: owner_id}
    with connect_stack_postgres(resources) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO access_control_principals (user_id, kind, display_name, created_by) "
                "VALUES (%s, 'human', %s, NULL) ON CONFLICT (user_id) DO NOTHING",
                (owner_id, owner_id),
            )
            cur.execute(
                "INSERT INTO access_control_policies (user_id, scopes) VALUES (%s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET scopes = EXCLUDED.scopes",
                (owner_id, ["*"]),
            )
            cur.execute(
                "INSERT INTO access_control_policies (user_id, scopes, policy_data) VALUES (%s, %s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET scopes = EXCLUDED.scopes, policy_data = EXCLUDED.policy_data",
                (key_id, scope_list, Json(key_policy_data)),
            )
        conn.commit()
    return raw


def seed_principal_policy(resources: StackResources, *, user_id: str, scopes: Sequence[str]) -> None:
    """Seed a top-level principal and its condition-free policy — the standing an identity
    provider's own user needs to be admitted (a non-key identity carries no owner claim)."""
    with connect_stack_postgres(resources) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO access_control_principals (user_id, kind, display_name, created_by) "
                "VALUES (%s, 'human', %s, NULL) ON CONFLICT (user_id) DO NOTHING",
                (user_id, user_id),
            )
            cur.execute(
                "INSERT INTO access_control_policies (user_id, scopes) VALUES (%s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET scopes = EXCLUDED.scopes",
                (user_id, list(scopes)),
            )
        conn.commit()


def seed_editor_key(infra: Infra, resources: StackResources, *, owner_id: str, key_id: str) -> str:
    """Seed an owner principal holding the stack's ``editor`` role and its key.

    The owner's policy is what ``roles.apply_role(owner, "editor")`` writes: the stored
    ``editor`` role's scopes and condition, and the ``editor`` role pointer in ``policy_data``;
    the key inherits both through its owner. The role is read from the stack's role store, which
    the stack seeds at boot, so this runs once the stack has booted; a stack holding no active
    ``editor`` role raises. Returns the raw ``sk-...`` token.
    """
    from tai42_contract.access_control.models import RoleDefinition
    from tai42_skeleton.access_control.roles import ROLE_POINTER_KEY

    raw = seed_owner_and_key(infra, resources, owner_id=owner_id, key_id=key_id, scopes=["*"])
    with connect_stack_postgres(resources) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT v.body FROM versioned_documents d "
                "JOIN versioned_document_versions v ON v.document_id = d.id AND v.version = d.active_version "
                "WHERE d.kind = 'role' AND d.is_active AND d.name = %s",
                ("editor",),
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError(
                    "the stack holds no active 'editor' role: seed an editor key once the stack has booted"
                )
            role = RoleDefinition(**row[0])
            if role.condition is None:
                raise RuntimeError("the stack's 'editor' role carries no condition: apply_role refuses to assign it")
            cur.execute(
                "UPDATE access_control_policies SET scopes = %s, condition = %s, policy_data = %s WHERE user_id = %s",
                (list(role.scopes), Json(role.condition.model_dump()), Json({ROLE_POINTER_KEY: "editor"}), owner_id),
            )
        conn.commit()
    return raw


@dataclass(frozen=True)
class SeededKey:
    """A seeded key of an account: ``key_id`` acts as its principal ``owner_id``, authenticating with ``token``."""

    owner_id: str
    key_id: str
    token: str

    def api(self, base_url: str) -> ApiClient:
        """A client of the app at ``base_url`` authenticated as this key."""
        return ApiClient(base_url, auth_token=self.token)


def seed_editor_principal(infra: Infra, resources: StackResources, *, owner_id: str, key_id: str) -> SeededKey:
    """Seed an editor-role account ``owner_id`` and its first key ``key_id`` (:func:`seed_editor_key`)."""
    token = seed_editor_key(infra, resources, owner_id=owner_id, key_id=key_id)
    return SeededKey(owner_id=owner_id, key_id=key_id, token=token)


def seed_another_key(infra: Infra, resources: StackResources, key: SeededKey, *, key_id: str) -> SeededKey:
    """Seed the key ``key_id``, another key of ``key``'s account."""
    token = seed_owner_and_key(infra, resources, owner_id=key.owner_id, key_id=key_id, scopes=["*"])
    return SeededKey(owner_id=key.owner_id, key_id=key_id, token=token)


def remint_key(infra: Infra, resources: StackResources, key: SeededKey) -> SeededKey:
    """Mint ``key`` again under its id: a new token and a new per-mint fingerprint, the old ones dead.

    The live stack's workers cache each policy under the policy-version counter, so the rewrite
    bumps it as a mint does, and the next read is of the new fingerprint.
    """
    token = seed_owner_and_key(infra, resources, owner_id=key.owner_id, key_id=key.key_id, scopes=["*"])
    _bump_policy_version(resources)
    return SeededKey(owner_id=key.owner_id, key_id=key.key_id, token=token)


def write_principal_disabled(resources: StackResources, user_id: str, *, disabled: bool) -> None:
    """Write ``user_id``'s ``disabled`` marker to its two stored homes, then bump the policy version.

    Of what a disable through a door does, only that: no end act, so the principal's sessions stand as they were; no
    accounts provider credential write, so its login sessions and its own ``disabled`` row are left as they were; no
    policy history entry.
    """
    with connect_stack_postgres(resources) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE access_control_principals SET disabled = %s WHERE user_id = %s", (disabled, user_id))
            if cur.rowcount != 1:
                raise LookupError(f"the stack holds no principal {user_id!r}")
            if disabled:
                cur.execute(
                    "UPDATE access_control_policies SET policy_data = policy_data || %s WHERE user_id = %s",
                    (Jsonb({DISABLED_CLAIM: True}), user_id),
                )
            else:
                cur.execute(
                    "UPDATE access_control_policies SET policy_data = policy_data - %s WHERE user_id = %s",
                    (DISABLED_CLAIM, user_id),
                )
            if cur.rowcount != 1:
                raise LookupError(f"the stack holds no policy of principal {user_id!r}")
        conn.commit()
    _bump_policy_version(resources)


def _bump_policy_version(resources: StackResources) -> None:
    """Bump the policy-version counter the live stack's workers cache each policy under, as a store write does."""
    from tai42_skeleton.access_control.settings import AccessControlSettings

    client = redis.Redis.from_url(resources.redis_url)
    try:
        client.incr(AccessControlSettings.model_fields["policy_version_key"].default)
    finally:
        client.close()


def seed_route_rows(resources: StackResources, rows: Sequence[tuple[str, str, str | None]]) -> None:
    """Upsert ``(url, scope_id, pattern)`` rows into the Postgres route store the
    access-control verifier reads. ``pattern`` is a regex for a dynamic mapping or
    ``None`` for an exact-path mapping."""
    with connect_stack_postgres(resources) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO access_control_routes (url, scope_id, pattern) VALUES (%s, %s, %s) "
                "ON CONFLICT (url) DO UPDATE SET scope_id = EXCLUDED.scope_id, pattern = EXCLUDED.pattern",
                list(rows),
            )
        conn.commit()


# The two-tier route mapping the browser-e2e studio stack runs. Tier one
# (``ACCESS_CONTROL_PATH_PATTERNS``): a request-path regex names a route TEMPLATE. Tier two
# (the PG route store seeded by ``seed_studio_auth``): each template resolves to a resource
# id. ``studio_authed`` (every other ``/api`` route) carries a negative lookahead excluding
# the plugin studio-asset door so the registry listing stays authed. The interactions
# callback and served-media routes are ``authed=False`` capability urls — the verifier's
# declared-public tier resolves them public straight from the route registration, so they
# need NO carve-out here (the ``studio_authed`` catch-all may cover them; the
# declared-public tier short-circuits above the route table).
#
# Dropping the explicit callback/media entries from this published map (they moved to the
# declared-public tier) is a BREAKING change to this exported constant, so it ships as a major.
STUDIO_PATH_PATTERNS: dict[str, str] = {
    r"/api/(?!plugins/[^/]+/studio/).*": "/studio_authed",
    r"/(?!api(?:/|$)).*": "/public_spa",
    r"/api/plugins/[^/]+/studio/.*": "/public_assets",
}

# The single protected resource id the Studio's ``*``-scope key is authorized
# for; the blanket authed-``/api`` pattern resolves to it.
STUDIO_RESOURCE_ID = "studio"


def seed_studio_routes(resources: StackResources) -> None:
    """Seed the browser-e2e studio stack's tier-two route→resource table the
    ``STUDIO_PATH_PATTERNS`` templates resolve through — ``studio_authed`` → the ``studio``
    resource, the public SPA/asset templates → the public marker, and ``/metrics`` (an authed
    route the operator opens) pinned public. The readiness probes ``/health``/``/ready``, the
    interactions callback, and the served-media routes need no row: they register
    ``authed=False`` and the verifier's declared-public tier publics them from that registration.

    The unseeded setup stack seeds only these rows (no owner or key): the ``/health`` probe is
    public by declaration and the public ``/login`` + ``/api/setup`` doors answer while
    ``needs_setup`` stays true, and the owner's key minted through the setup door authorizes
    ``studio_authed`` once it exists."""
    seed_route_rows(
        resources,
        [
            ("/metrics", "public", None),
            ("/studio_authed", STUDIO_RESOURCE_ID, None),
            ("/public_spa", "public", None),
            ("/public_assets", "public", None),
        ],
    )


def seed_studio_auth(infra: Infra, resources: StackResources, *, api_key: str) -> str:
    """Seed the browser-e2e studio stack's auth: a ``*``-scope root key pinned to
    ``api_key`` (the value Playwright pastes at ``/login``), and the tier-two
    route→resource table (:func:`seed_studio_routes`). Returns the raw root token."""
    raw = seed_owner_and_key(infra, resources, owner_id="studio-owner", key_id="studio-root", scopes=["*"], raw=api_key)
    seed_studio_routes(resources)
    return raw


#: The admin principal a ``seed_auth`` stack is seeded with, outside any accounts provider, and its root key.
ROOT_OWNER_ID = "e2e-owner"
ROOT_KEY_ID = "e2e-root"


def seed_bootstrap_key(infra: Infra, resources: StackResources, *, uncovered: Sequence[str] = ()) -> str:
    """Seed the ``e2e-owner`` principal and its root ``e2e-root`` ``*``-scope key plus a
    catch-all route→scope table so every route resolves to a scope the root satisfies
    (enforcement denies any route with no scope mapping) and the ``e2e-all`` scope is
    mintable for keys the tests provision. Returns the raw root token.

    Each path of ``uncovered`` is left out of the catch-all, mapped by no row until a test maps it."""
    raw = seed_owner_and_key(infra, resources, owner_id=ROOT_OWNER_ID, key_id=ROOT_KEY_ID, scopes=["*"])
    # Enforcement denies any route with no scope mapping, so seed the route table: pin
    # ``/metrics`` (an authed route the operator opens) public, and map every other path to
    # "e2e-all" via a negative-lookahead pattern that never captures it (deny-wins would
    # otherwise re-protect it). ``/health`` is public by its own declaration and needs no row.
    left_out = "|".join(re.escape(path.removeprefix("/")) + "$" for path in ("/metrics", *uncovered))
    seed_route_rows(
        resources,
        [
            ("/metrics", "public", None),
            ("/e2e-all-routes", "e2e-all", rf"^/(?!{left_out}).*$"),
        ],
    )
    return raw


def seed_bridge_authz(infra: Infra, resources: StackResources) -> str:
    """Seed the messaging-bridge stack's auth before boot: a root ``*``-scope key plus a
    route table that pins the unauthenticated channel webhook routes public.

    The channel inbound/status routes carry their OWN signature auth (Twilio HMAC, Meta
    X-Hub-Signature-256), so they must resolve to ``public`` or the access-control guard
    would 403 them before the plugin's signature check runs. The authed channel doors under
    that public family (the web entry-gate management doors, the WhatsApp Flow encryption
    door) are re-pinned to ``e2e-all``. Every other path maps to the
    ``e2e-all`` scope the root satisfies and the tests mint keys against; ``/metrics`` (an
    authed route the operator opens) is pinned public, and the readiness probes are public by
    their own declaration so boot's readiness wait is not itself denied. Returns the raw root
    token."""
    raw = seed_owner_and_key(infra, resources, owner_id=BRIDGE_OWNER, key_id="bridge-root", scopes=["*"])
    seed_route_rows(
        resources,
        [
            ("/metrics", "public", None),
            # Every channel webhook route (twilio inbound/status, whatsapp inbound) and the web
            # channel's PUBLIC chat routes: unauthenticated at the platform edge, authenticated
            # by the provider signature or the visitor's session cookie.
            ("/bridge-channels", "public", r"^/api/channels/.*$"),
            # The web entry-gate MANAGEMENT doors are authed (platform api key): pin them to
            # e2e-all so the blanket public channel rule above does not open them. Deny wins
            # across tiers, so the path resolving to BOTH ids stays protected — an unauthed
            # caller is refused, the operator (root) is admitted.
            ("/bridge-web-gates", "e2e-all", r"^/api/channels/web/gates(?:/.*)?$"),
            # The WhatsApp Flow encryption provisioning door is authed and admin-only: pinned to
            # e2e-all for the same reason, so an unauthed caller is refused before the fence.
            ("/bridge-whatsapp-flow-encryption", "e2e-all", r"^/api/channels/whatsapp/flow-encryption$"),
            # The readiness probes, the interactions callback and the served-media routes need
            # no row: all register ``authed=False``, so the verifier's declared-public tier
            # publics them straight from the route registration, above the route table.
            # Everything else (the authed conversation-route CRUD, the message door, key
            # mint, schedules) → e2e-all, excluding ``/metrics`` (its own public row) and the
            # public channel shapes so deny-wins never re-protects them.
            (
                "/bridge-protected",
                "e2e-all",
                r"^/(?!metrics$)(?!api/channels/).*$",
            ),
        ],
    )
    return raw


def seed_stripe_authz(infra: Infra, resources: StackResources) -> str:
    """Seed the Stripe payments stack's auth before boot: a root ``*``-scope key plus a
    route table that pins the unauthenticated payment routes public.

    The Stripe webhook ingress is unauthenticated by nature — it carries no platform API
    key (the topic's ``stripe`` verifier checks its signature). It needs NO row: the webhook
    route registers ``authed=False``, so the verifier's declared-public tier publics it
    straight from its registration (whatever its path shape), and a route row could not
    re-protect it anyway — the declaration is authoritative above the route table. The
    interactions callback and served-media routes are public by the same declaration. Every
    other path — ``/mcp`` included — maps to the ``e2e-all`` scope the root satisfies;
    ``/metrics`` (an authed route the operator opens) is pinned public, and the readiness
    probes are public by their own declaration so boot's readiness wait is not itself denied.
    Returns the raw root token."""
    raw = seed_owner_and_key(infra, resources, owner_id="stripe-owner", key_id="stripe-root", scopes=["*"])
    seed_route_rows(
        resources,
        [
            ("/metrics", "public", None),
            # The webhook ingress, readiness probes, interactions callback and served-media
            # routes need no row: all register ``authed=False`` and resolve public by
            # declaration, above the route table. Everything else (the verifier bind, hook
            # register, preset create, the MCP edge) → e2e-all, excluding ``/metrics`` (its
            # own public row) so deny-wins never re-protects it.
            (
                "/stripe-protected",
                "e2e-all",
                r"^/(?!metrics$).*$",
            ),
        ],
    )
    return raw


def seed_projection_authz(infra: Infra, resources: StackResources) -> tuple[str, str]:
    """Seed the projection-authz stack's owner principal, its two keys + route table, before boot.

    Returns ``(root_token, limited_token)`` — both keys of the ``proj-owner`` admin principal.
    ``root`` carries the ``*`` scope; the
    ``limited`` key carries ONLY ``mcp-access``. The route table pins ``/mcp`` to the
    ``mcp-access`` scope (so the limited key's bearer PASSES the HTTP guard and
    reaches the MCP tool edge) while every projected operation's own synthesized
    route (e.g. ``/api/config/reload``) maps to ``e2e-all`` — which the limited key
    LACKS. So the limited key authenticates and dispatches, then the tool-edge authz
    check denies the specific projected op with a ``PermissionDeniedError``-backed
    ``ToolError``; the root key's ``*`` satisfies both and is allowed. ``/metrics`` (an authed
    route the operator opens) is pinned public, and the readiness probes are public by their
    own declaration so boot's readiness wait is not itself denied."""
    root = seed_owner_and_key(infra, resources, owner_id="proj-owner", key_id="proj-root", scopes=["*"])
    limited = seed_owner_and_key(infra, resources, owner_id="proj-owner", key_id="proj-limited", scopes=["mcp-access"])
    seed_route_rows(
        resources,
        [
            ("/metrics", "public", None),
            # The MCP transport endpoint itself: reachable by a key carrying
            # ``mcp-access`` (the limited key) or ``*`` (root). The exact row wins for
            # ``/mcp``; the protected pattern below excludes it so ``/mcp`` resolves to
            # this scope alone (not also ``e2e-all``, which deny-wins would apply).
            ("/mcp", "mcp-access", None),
            # Every OTHER path (a projected op's synthesized route included) → e2e-all,
            # excluding ``/metrics`` (its own public row) and ``/mcp``. The readiness probes
            # are public by declaration and need no row.
            ("/proj-protected", "e2e-all", r"^/(?!metrics$)(?!mcp$).*$"),
        ],
    )
    return root, limited


def seed_admin_bypass_authz(infra: Infra, resources: StackResources) -> tuple[str, str]:
    """Seed the admin-bypass stack's owner principal, its two keys + a DELIBERATELY PARTIAL route table.

    Returns ``(admin_token, scoped_token)`` — both keys of the ``bypass-owner`` admin
    principal. ``admin`` carries the condition-free ``*`` policy under its ``*`` owner, so it
    is the SUPER-ADMIN discriminator (``is_admin=True``) the ``ResourceGuardMiddleware``
    admits on an unmapped route. ``scoped`` carries ONLY ``bypass-probe`` (a non-``*`` scope),
    so it is never admin.

    Unlike the other auth seeds, this table has NO catch-all pattern: it pins ``/metrics`` (an
    authed route the operator opens) public and maps one real route (``/api/manifest``) to
    ``bypass-probe``, but deliberately leaves ``/api/tools`` (a real authenticated GET) with no
    row. So ``/api/tools`` resolves to no resource and hits the middleware's CASE A: the admin
    discriminator is admitted by the super-admin carve-out, while the scoped key is denied
    ``Forbidden: Route not configured``. A catch-all would hide CASE A, so it is omitted. The
    readiness probes are public by their own declaration and need no row."""
    admin = seed_owner_and_key(infra, resources, owner_id="bypass-owner", key_id="bypass-admin", scopes=["*"])
    scoped = seed_owner_and_key(
        infra, resources, owner_id="bypass-owner", key_id="bypass-scoped", scopes=["bypass-probe"]
    )
    seed_route_rows(
        resources,
        [
            ("/metrics", "public", None),
            # The one explicitly-mapped real route the scoped key is authorized for, so a
            # non-admin denial on the UNMAPPED /api/tools is provably CASE A (not-configured),
            # not a blanket scope denial. A pure in-process read, needs no backend worker.
            ("/api/manifest", "bypass-probe", None),
        ],
    )
    return admin, scoped
