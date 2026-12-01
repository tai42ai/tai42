"""The CLI↔route parity gate.

Every registered ``/api/*`` route the server exposes must be reachable from the
terminal. This asserts ``registered_routes - allowlist`` is a subset of
``covered_routes``, where the covered set is built from the ``@covers(...)``
attribution every remote command declares and the registered set comes from the
shared enumeration primitive
:func:`load_api_routes` — the SAME primitive the OpenAPI coverage gate uses.

A newly added ``/api/*`` route with no CLI command FAILS this test loudly, so the
parity can never silently drift. Every route with no CLI command is named in the
explicit allowlist below: one deliberately withheld from the CLI (its caller is a
browser or an external party, or it serves assets) or one the CLI carries no command for.
"""

from __future__ import annotations

# Importing the app imports every remote command module, populating COVERED_ROUTES.
import tai42_cli.app  # noqa: F401
from tai42_cli.commands._common import COVERED_ROUTES

from tai42_skeleton.app.route_registry import load_api_routes

# Routes with no CLI command: those withheld from the CLI (their caller is a browser or an
# external party, or they serve assets) and those the CLI carries no command for. Each entry
# is a ``(METHOD, path)`` pair, so an allowlisted path excuses ONLY its named
# method(s), never every method that path might also carry. (Internal health probes
# such as ``/health`` and ``/metrics`` are not ``/api/*`` routes, so
# ``load_api_routes`` never enumerates them and they need no entry here.)
ALLOWLIST: set[tuple[str, str]] = {
    ("POST", "/api/connections/oauth/complete"),  # browser OAuth callback
    ("GET", "/api/interactions/callback/{ticket}"),  # unauthenticated external answer route
    ("POST", "/api/interactions/callback/{ticket}"),  # unauthenticated external answer route
    ("POST", "/api/interactions/callback/{ticket}/react"),  # unauthenticated channel mid-form reaction route
    ("POST", "/api/interactions/{interaction_id}/react"),  # in-app Studio mid-form reaction door (browser)
    ("GET", "/api/interactions/media/{media_id}"),  # unauthenticated served-media capability url (browser/vendor)
    ("HEAD", "/api/interactions/media/{media_id}"),  # same capability url, headers-only probe (browser/vendor)
    ("POST", "/api/conversations/{route_name}/messages"),  # authed client/adapter door, not an operator function
    ("POST", "/api/conversations/{route_name}/events"),  # authed integration event door, not an operator function
    ("GET", "/api/plugins/{name}/studio/{path:path}"),  # studio SPA asset serving
    ("GET", "/api/login/methods"),  # public pre-auth login screen (browser)
    ("POST", "/api/auth/logout"),  # browser/session logout, not an operator function
    ("GET", "/api/auth/capabilities"),  # studio mint-capability gating (browser)
    ("GET", "/api/auth/roles"),  # Members page role action (browser)
    ("GET", "/api/auth/members"),  # studio members-admin listing (browser)
    # NB the settings-profiles surface is CLI-covered (``tai config profile ...``), so
    # those routes are attributed via ``@covers`` and NOT allowlisted.
    # manifest secret-env + preserved-read surface — a Studio door; no CLI command covers it.
    ("GET", "/api/manifest/preserved"),  # studio manifest-screen MCP editor read
    ("GET", "/api/manifest/mcp-env-refs"),  # studio mcp !ENV-refs checklist (names/booleans only)
    ("POST", "/api/mcp-config/secret-env"),  # studio combined env+manifest secret write
    # The administrator's connector doors of the marketplace; no CLI command covers them.
    ("POST", "/api/marketplace/discover"),  # look-up of an MCP server address
    ("PUT", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app"),  # set a connector's vendor app
    ("GET", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app"),  # read a connector's vendor app
    ("DELETE", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app"),  # remove a connector's vendor app
    ("GET", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app/discovery"),  # its sign-in discovery
    # The agent-template doors ``tai agents`` carries no command for (its verbs: list, get, create, versions,
    # rollback, rename, delete, share, unshare, defaults, kinds).
    ("POST", "/api/agents/{name}/versions"),  # a template's new version
    ("GET", "/api/agents/{name}/versions/{version}"),  # one version of a template
    ("PUT", "/api/agents/{name}/versions/{version}/tags"),  # a version's tags
    ("POST", "/api/agents/validate"),  # a draft checked against the template's refusals
}


def _registered_route_pairs() -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for meta in load_api_routes():
        for method in meta.methods:
            pair = (method, meta.path)
            if pair in ALLOWLIST:
                continue
            pairs.add(pair)
    return pairs


def test_every_registered_route_has_a_cli_command() -> None:
    registered = _registered_route_pairs()
    missing = sorted(pair for pair in registered if pair not in COVERED_ROUTES)
    assert not missing, f"registered /api routes with no CLI command: {missing}"


def test_no_attribution_targets_a_missing_route() -> None:
    # Every declared coverage entry must match a real registered route, so a
    # stale ``@covers`` (a route renamed/removed) is caught rather than masking a
    # genuine gap.
    registered_all = {(method, meta.path) for meta in load_api_routes() for method in meta.methods}
    stale = sorted(pair for pair in COVERED_ROUTES if pair not in registered_all)
    assert not stale, f"@covers attributions with no matching registered route: {stale}"


def test_allowlist_entries_are_registered() -> None:
    # An allowlist entry that no longer names a real ``(method, path)`` route is dead
    # — drop it, so the allowlist cannot silently excuse a future route by coincidence
    # of name.
    registered = {(method, meta.path) for meta in load_api_routes() for method in meta.methods}
    dead = sorted(pair for pair in ALLOWLIST if pair not in registered)
    assert not dead, f"allowlist entries that are not registered routes: {dead}"
