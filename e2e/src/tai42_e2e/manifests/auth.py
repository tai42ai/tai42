"""The auth and accounts stack profiles."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_e2e.manifests.core import build_async_park_stack
from tai42_e2e.manifests.feature_env import PUBLIC_BASE_URL, STUB_CHANNEL_MODULE, _base_env
from tai42_e2e.manifests.neutral_accounts import with_neutral_accounts
from tai42_e2e.manifests.tool_entries import (
    _CORE_ROUTERS,
    _EXTENSION_MODULES,
    _PROJECTED_API_TOOLS,
    _SEAMS_TOOLS_ENTRY,
    _builtin_entries,
    _probe_tools_entry,
)
from tai42_e2e.topology import StackConfig, StackResources, Topology

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants


def _auth_manifest(variants: Variants) -> dict:
    """The REPLICAS access-control manifest the auth and owned-keys stacks share: the
    pluggable identity provider, the stub channel, and the api-keys / login /
    notifications routers on top of the core set."""
    return {
        "default_routers": "none",
        "lifecycle_modules": [variants.identity.lifecycle_module],
        # A deliver-only stub channel (registers on import, mounts no route) so the
        # isolation suite can drive a channel-delivered ask — the ticket-contained
        # mode where the callback URL rides the channel — and pin the add-frame carries
        # no ticket.
        "channel_modules": [STUB_CHANNEL_MODULE],
        # The login router mounts the always-public claim-exchange door (POST
        # /api/login/claim) the owned-key onboarding leg exchanges against; the
        # notifications router mounts the internal sink's read/send doors the isolation
        # suite drives to prove per-identity audience filtering.
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.login",
            "tai42_skeleton.routers.notifications",
        ],
        "extensions_modules": _EXTENSION_MODULES,
        "backend_module": variants.backend.module,
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=True),
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }


def _auth_env(res: StackResources, variants: Variants) -> dict[str, str]:
    """The REPLICAS access-control env the auth and owned-keys stacks share: access
    control on, the identity provider's own auth-provider env, the pinned rate-limit
    windows, and the small recent-runs / notifications windows the completeness pins
    overflow."""
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env.update(variants.identity.auth_provider_env())
    # Pin BOTH rate-limit windows: exercise the 10-second burst window (L=10),
    # keep the per-minute window high enough that it can never trip first.
    env["TAI_RATE_LIMIT_FAMILIES__UNIVERSAL_WEBHOOK__BURST"] = "10"
    env["TAI_RATE_LIMIT_FAMILIES__UNIVERSAL_WEBHOOK__LIMIT"] = "1000"
    # Small recent-runs / notifications windows so the owned-key completeness pins can
    # overflow the shared window with a handful of records within the suite timeout (the
    # per-identity index/feed must still return the addressed identity's own record).
    env["TAI_TOOL_RUNS_RECENT_RUNS_LIMIT"] = "3"
    env["CHANNELS_NOTIFICATIONS_FEED_MAX"] = "5"
    # The deployment's public address: a channel-delivered ask mints its callback URL
    # from it and the MCP door advertises its resource under it. The host is never
    # dialled, but it must be an https value.
    env["TAI_PUBLIC_BASE_URL"] = PUBLIC_BASE_URL
    return env


def build_auth_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS with access control ON: the pluggable identity provider (records
    in its own store) + the Postgres policy store."""
    return StackConfig(
        name="auth",
        topology=Topology.REPLICAS,
        manifest=_auth_manifest(variants),
        env=_auth_env(res, variants),
        run_backend=True,
        run_metrics=True,
        auth=True,
    )


def build_owned_keys_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The auth stack plus the Postgres accounts provider — the owned-key suite's own
    deployment.

    The suite mints owners two ways: a human principal's accounts session mints
    self-owned keys from below (subset-checked), and the seeded admin mints keys owned
    by a service principal. Both need the accounts provider (password login, opaque
    ``tai-sess-`` sessions, invites) and the principals door alongside the identity
    provider that answers ``sk-`` keys, so this builder adds the accounts lifecycle
    module, the principals + accounts login/users routers, and orders the accounts
    provider ahead of the identity provider in the resolution chain. The generic member-admin
    doors (members directory + member-actions catalog/invoke) ride alongside so the suite
    provisions owners through the same seam the accounts suite uses. Every other axis is the
    shared auth profile, so ``auth_stack`` stays untouched for its own suites."""
    manifest = _auth_manifest(variants)
    manifest["lifecycle_modules"] = [variants.identity.lifecycle_module, "tai42_accounts_postgres"]
    manifest["routers_modules"] = [
        *manifest["routers_modules"],
        "tai42_skeleton.routers.principals",
        "tai42_skeleton.routers.members",
        "tai42_skeleton.routers.member_actions",
        "tai42_accounts_postgres.routes_login",
        "tai42_accounts_postgres.routes_users",
    ]
    env = _auth_env(res, variants)
    # Ordered resolution: the accounts provider claims its own session tokens, the
    # identity provider claims sk- keys; a non-matching provider is a MISS, not an error.
    env["ACCESS_CONTROL_AUTH_PROVIDERS"] = json.dumps(["accounts-postgres", variants.identity.name])
    return StackConfig(
        name="owned-keys",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=True,
        run_metrics=True,
        auth=True,
    )


def build_runs_scope_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The owned-keys deployment serving the runs index under the caller's scope — the home of
    who reads whose rows, traces and background runs.

    The owned-keys manifest and env (access control on, accounts sessions and service-owned
    keys, the tool-runs store, the runs index) plus the seams probes, whose ``e2e_run_probe``
    and ``e2e_usage_probe`` name the row they run in, and the fixture monitoring backend, which
    records, so every row carries a trace id the trace routes, mounted with the observability router, are
    checked against; the export bound is five rows."""
    owned = build_owned_keys_stack(res, variants)
    manifest = {
        **owned.manifest,
        "routers_modules": [*owned.manifest["routers_modules"], "tai42_skeleton.routers.observability"],
        "monitoring_module": "tai42_e2e_fixtures.monitor_backend",
        "tools": [*owned.manifest["tools"], _SEAMS_TOOLS_ENTRY],
    }
    return StackConfig(
        name="runs-scope",
        topology=Topology.REPLICAS,
        manifest=manifest,
        # A small export bound, so one person's handful of runs passes it.
        env={**owned.env, "TAI_RUNS_EXPORT_MAX_ROWS": "5"},
        run_backend=True,
        run_metrics=True,
        auth=True,
    )


#: The person-feed stack's neutral members, by member id: a member of two principals and a member of one.
PERSON_FEED_MEMBERS = {"e2e-feed-two": ["e2e-feed-pa", "e2e-feed-pb"], "e2e-feed-one": ["e2e-feed-pc"]}


def build_person_feed_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The owned-keys stack with the neutral accounts provider owning ``PERSON_FEED_MEMBERS`` — the home
    of a member's write addressed to another principal of their own person.

    The members' principals are created through the principals door and act through keys the root
    mints for them; the provider logs no one in."""
    base = build_owned_keys_stack(res, variants)
    return with_neutral_accounts(replace(base, name="person-feed"), PERSON_FEED_MEMBERS)


def build_async_park_authz_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The async-park stack with access control ON — the home of the park rebind under a real
    second principal.

    Same two-replica, backendless park wiring as ``build_async_park_stack`` (park on A, resolve
    on B) with the identity provider + Postgres policy store wired ON, so a key acts as its own
    principal: another principal's key parks, a different identity answers, and the resume runs under the
    key the park stored. Booted with ``seed_auth=True`` (the fixture passes it to ``boot_stack``) so
    the stack token is the seeded root key."""
    from dataclasses import replace

    base = build_async_park_stack(res, variants)
    manifest = {**base.manifest, "lifecycle_modules": [variants.identity.lifecycle_module]}
    env = {**base.env, "ACCESS_CONTROL_ENABLE": "true", **variants.identity.auth_provider_env()}
    return replace(base, name="async-park-authz", manifest=manifest, env=env, auth=True)


# The setup door's known token. Pinning a known value drives the gated ``POST /api/setup``
# initialize path deterministically (the auto-token is logged only by the SET-NX winner, so
# a spec could not read it) while still exercising the gate. The auto-token SET-NX
# convergence rests on the skeleton's own unit tests. The Studio UI lane matches it through
# ``e2e/ui/tests/helpers.ts`` ``SETUP_TOKEN``.
_SETUP_TOKEN = "e2e-setup-token"


def build_setup_stack(res: StackResources, variants: Variants) -> StackConfig:
    """Access control ON with the redis key provider and NO seeded key — a one-worker,
    busless stack so readiness is HTTP ``/health`` alone, the fresh install the setup door
    serves. The public ``/api/setup`` door (its own ``routers_modules``
    entry) initializes the deployment behind the pinned setup token; ``login`` makes
    ``needs_setup`` observable, ``principals`` carries the principal listing, and ``api_keys``
    carries the authed ``/api/auth/me`` the owner's minted key then reaches."""
    manifest = {
        "default_routers": "none",
        "lifecycle_modules": [variants.identity.lifecycle_module],
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.setup",
            "tai42_skeleton.routers.login",
            "tai42_skeleton.routers.principals",
        ],
        "extensions_modules": _EXTENSION_MODULES,
        "tools": [*_builtin_entries()],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env.update(variants.identity.auth_provider_env())
    env["TAI_SETUP_TOKEN"] = _SETUP_TOKEN
    return StackConfig(
        name="setup",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=True,
    )


def build_accounts_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS with access control ON, the Postgres accounts provider alongside
    the redis key provider.

    ``accounts-postgres`` owns password login, opaque ``tai-sess-`` sessions, and
    invites in its own ``accounts_*`` tables (applied into the e2e template DB, so
    the per-stack clone carries them); ``redis`` keeps ``sk-`` API keys validatable
    on the same deployment. The public ``/api/login`` aggregator + the plugin's
    login/users routers are mounted, plus the authed ``/api/system/kinds`` door, the door registry's
    ``/api/doors`` and the backup doors (the plugin's ``accounts`` archive restores through them).
    Seeded with a root key (``seed_auth=True``) so a spec can compare key-auth and
    session-auth against one stack. The setup door is mounted (``routers.setup``) behind the
    pinned ``TAI_SETUP_TOKEN``; the deployment is seeded, so the door answers 409 and a
    fresh owner-through-setup spec uses ``build_accounts_fresh_stack`` instead."""
    manifest = {
        "default_routers": "none",
        "lifecycle_modules": ["tai42_identity_redis", "tai42_accounts_postgres"],
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.login",
            "tai42_skeleton.routers.setup",
            "tai42_skeleton.routers.principals",
            "tai42_skeleton.routers.members",
            "tai42_skeleton.routers.member_actions",
            "tai42_skeleton.routers.system_kinds",
            "tai42_skeleton.routers.doors",
            "tai42_skeleton.routers.backup",
            "tai42_accounts_postgres.routes_login",
            "tai42_accounts_postgres.routes_users",
        ],
        "extensions_modules": _EXTENSION_MODULES,
        "backend_module": variants.backend.module,
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=True),
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    # Ordered resolution: the accounts provider claims its own session tokens, the
    # redis provider claims sk- keys; a non-matching provider is a MISS, not an error.
    env["ACCESS_CONTROL_AUTH_PROVIDERS"] = json.dumps(["accounts-postgres", "redis"])
    # The access-control policy store binds to the ``default`` database (skeleton
    # component); the accounts plugin binds to the SAME clone (its component's binding
    # also defaults to ``default``), the template carrying both schemas — both resolve
    # through the default database _base_env already declares; no per-store PG env here.
    env["TAI_SETUP_TOKEN"] = _SETUP_TOKEN
    # The accounts plugin's login-throttle counters ride its own TAI_ACCOUNTS_REDIS_URL,
    # the Redis identity provider reads TAI_IDENTITY_REDIS_URL, and the access-control gate
    # reads ACCESS_CONTROL_REDIS_URL — all pointed at this stack's e2e Redis by
    # _redis_feature_env; sessions live in Postgres. /api/login needs no path/pattern env —
    # its always-public prefix makes the login namespace public code-side.
    return StackConfig(
        name="accounts",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=True,
        run_metrics=True,
        auth=True,
    )


def build_accounts_fresh_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The accounts provider on a one-worker, busless stack with NO seeded owner — the fresh
    install the setup door initializes.

    A fresh access-controlled deployment has no credential, and one cannot be seeded without
    an owner principal (which would flip ``needs_setup`` false). A one-worker, backend-less stack keeps
    readiness to HTTP ``/health`` alone. Cross-replica session resolution is proven on the
    seeded REPLICAS accounts stack (``test_boot_reload_no_quarantine``); this stack proves
    setup + login-attach + login on a real fresh accounts deployment."""
    manifest = {
        "default_routers": "none",
        "lifecycle_modules": ["tai42_identity_redis", "tai42_accounts_postgres"],
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.login",
            "tai42_skeleton.routers.setup",
            "tai42_skeleton.routers.principals",
            "tai42_skeleton.routers.members",
            "tai42_skeleton.routers.member_actions",
            "tai42_skeleton.routers.system_kinds",
            "tai42_accounts_postgres.routes_login",
            "tai42_accounts_postgres.routes_users",
        ],
        "extensions_modules": _EXTENSION_MODULES,
        "tools": [*_builtin_entries()],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env["ACCESS_CONTROL_AUTH_PROVIDERS"] = json.dumps(["accounts-postgres", "redis"])
    env["TAI_SETUP_TOKEN"] = _SETUP_TOKEN
    return StackConfig(
        name="accounts-fresh",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=True,
    )


def _busless_auth_manifest(variants: Variants) -> dict:
    """Access control ON with the pluggable identity provider and the api-keys router (the
    ``/api/auth/me`` read and the ``/api/auth/public-routes`` writes), on no backend: a
    one-worker, busless stack whose readiness is HTTP ``/health`` alone."""
    return {
        "default_routers": "none",
        "lifecycle_modules": [variants.identity.lifecycle_module],
        "routers_modules": [*_CORE_ROUTERS, "tai42_skeleton.routers.api_keys"],
        "extensions_modules": _EXTENSION_MODULES,
        "tools": [*_builtin_entries()],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }


def _busless_auth_env(res: StackResources, variants: Variants) -> dict[str, str]:
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env.update(variants.identity.auth_provider_env())
    return env


def build_embed_prefix_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The embed host serving the tai app under the ``/mnt`` path prefix
    (``tai42_e2e_fixtures.embed_prefix_main``) with access control ON: every request
    reaches the app with ``root_path="/mnt"``, the shape whose access-control decisions must
    read the root-stripped path. One app process, no backend, busless."""
    return StackConfig(
        name="embed-prefix",
        topology=Topology.MULTIWORKER,
        manifest=_busless_auth_manifest(variants),
        env=_busless_auth_env(res, variants),
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=True,
        embed=True,
        embed_app="tai42_e2e_fixtures.embed_prefix_main:app",
        path_prefix="/mnt",
    )


def build_sse_auth_stack(res: StackResources, variants: Variants) -> StackConfig:
    """``tai serve --transport sse`` with access control ON: the SSE event stream at ``/sse``
    and its message endpoint mounted at ``/messages``. One worker (an SSE session is pinned to
    the worker that opened it), no backend, busless."""
    return StackConfig(
        name="sse-auth",
        topology=Topology.MULTIWORKER,
        manifest=_busless_auth_manifest(variants),
        env=_busless_auth_env(res, variants),
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=True,
        transport="sse",
    )


# The MCP door profiles. The fixture provider declares ``MCP_DOOR_AUTHORIZATION_SERVER`` and
# accepts ``MCP_DOOR_STATIC_TOKEN`` as ``MCP_DOOR_USER_ID``; the door advertises under
# ``PUBLIC_BASE_URL`` on every replica (the host is never dialled: a test reads the
# documents over the loopback origin).
MCP_DOOR_PROVIDER_MODULE = "tai42_e2e_fixtures.door_identity_provider"
MCP_DOOR_AUTHORIZATION_SERVER = "https://issuer.e2e.local/realm"
MCP_DOOR_STATIC_TOKEN = "door-static-e2e-token"
MCP_DOOR_USER_ID = "door-user"


def _with_door_provider(manifest: dict, env: dict[str, str], variants: Variants) -> None:
    """Add the declaring fixture provider after the stack's identity provider, and the door's env."""
    manifest["lifecycle_modules"] = [*manifest["lifecycle_modules"], MCP_DOOR_PROVIDER_MODULE]
    providers = json.loads(variants.identity.auth_provider_env()["ACCESS_CONTROL_AUTH_PROVIDERS"])
    env["ACCESS_CONTROL_AUTH_PROVIDERS"] = json.dumps([*providers, "door-static"])
    env["E2E_DOOR_AUTHORIZATION_SERVER"] = MCP_DOOR_AUTHORIZATION_SERVER
    env["E2E_DOOR_STATIC_TOKEN"] = MCP_DOOR_STATIC_TOKEN
    env["E2E_DOOR_USER_ID"] = MCP_DOOR_USER_ID


def build_mcp_door_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS with access control ON, the declaring fixture provider beside the stack's
    identity provider, and the public URL set: the MCP door advertised on every replica.

    The sub-MCP composition router is mounted (in the core router set) over the durable
    sub-MCP store, so a slug registered through replica A is served on replica B."""
    manifest = _auth_manifest(variants)
    env = _auth_env(res, variants)
    _with_door_provider(manifest, env, variants)
    return StackConfig(
        name="mcp-door",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=True,
        run_metrics=True,
        auth=True,
    )


def build_mcp_door_without_public_url_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The declaring fixture provider with NO public URL: the door advertises nothing and
    the boot logs one warning naming the setting. One worker, no backend, busless."""
    manifest = _busless_auth_manifest(variants)
    env = _busless_auth_env(res, variants)
    _with_door_provider(manifest, env, variants)
    return StackConfig(
        name="mcp-door-no-url",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=True,
    )


def build_mcp_door_without_provider_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The public URL set but no provider that declares an authorization server: the door
    advertises nothing. One worker, no backend, busless."""
    env = _busless_auth_env(res, variants)
    env["TAI_PUBLIC_BASE_URL"] = PUBLIC_BASE_URL
    return StackConfig(
        name="mcp-door-no-provider",
        topology=Topology.MULTIWORKER,
        manifest=_busless_auth_manifest(variants),
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=True,
    )


def build_mcp_door_studio_routes_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The MCP door on a deployment that serves the Studio routes (``default_routers: "all"``,
    the SPA catch-all last), so a GET under the sub-MCP mount must reach the sub-MCP router,
    not the catch-all. One worker, no backend, busless."""
    manifest = {
        "default_routers": "all",
        "lifecycle_modules": [variants.identity.lifecycle_module],
        "extensions_modules": _EXTENSION_MODULES,
        "tools": [_probe_tools_entry(with_backend_branches=False), *_builtin_entries()],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _busless_auth_env(res, variants)
    env["TAI_PUBLIC_BASE_URL"] = PUBLIC_BASE_URL
    _with_door_provider(manifest, env, variants)
    return StackConfig(
        name="mcp-door-studio-routes",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=True,
    )
