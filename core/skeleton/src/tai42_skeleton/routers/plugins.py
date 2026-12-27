"""Studio-plugin registry + asset serving + SPA hosting.

Three surfaces, split by trust (the unauthenticated surface is limited to
callback doors + static Studio UI assets; everything carrying data stays authed):

- ``GET /api/plugins`` (AUTHED) — lists installed Studio plugins' manifest
  CONTENTS from the startup-built registry. ``Cache-Control: no-cache``.
- ``GET /api/plugins/{name}/studio/{path}`` (PUBLIC) — serves a plugin's
  ``studio/`` dist files, but ONLY those in the plugin's integrity set: strict
  realpath-under-root traversal defense, the served path checked against the
  plugin's SRI-pinned served URLs (an unlisted, un-scanned file 404s), explicit
  content-type mapping (never OS guessing, never ``text/html``), the
  ``studio-manifest.json`` file excluded on the realpath basename, and
  ``Cache-Control: no-cache``: a plugin's file may keep its name when its bytes change.
- ``GET /{path}`` (PUBLIC, SPA history fallback) — serves the built Studio SPA:
  static files as-is; an extensionless GET (a history-API route) falls back to
  ``index.html`` with the security headers, the per-response CSP nonce, and the
  injected import map, while a MISSING static asset (an extension-bearing path
  that is not ``.html``) is a genuine 404 — never the HTML shell, so a missing
  binary asset can't be masked as ``text/html`` (the SPA-fallback contract).

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.

ORDERING (load-bearing): the SPA catch-all matches ANY path outside the control plane,
and FastMCP matches custom routes in registration (import) order, so this router
MUST be listed LAST in ``manifest.routers_modules`` — otherwise its catch-all
shadows sibling routes registered after it. The catch-all is upgraded to a
``SpaFallbackRoute`` (the call at the bottom of this module), whose ``matches()``
never matches a control-plane path (``/api`` and the streamable-http transport): an
unknown one falls to the router's native 404 (rendered as the shared JSON error
envelope) and a known route keeps its native method match, so a misorder surfaces as a visible 404 on the shadowed
route rather than a silent wrong-serve, but correct ordering is the contract.
"""

from __future__ import annotations

import logging
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry import DeclaredRouteMetadata
from tai42_skeleton.operations import operation_metadata_of, register_operation_route
from tai42_skeleton.operations.plugins import list_studio_plugins as _list_studio_plugins_op
from tai42_skeleton.plugins.registry import (
    STUDIO_MANIFEST_FILENAME,
    StudioPluginError,
    current_registry,
    resolve_under,
)
from tai42_skeleton.plugins.serving import (
    HTML_CONTENT_TYPE,
    asset_content_type,
    generate_nonce,
    inject_importmap,
    security_headers,
)
from tai42_skeleton.plugins.settings import plugins_settings
from tai42_skeleton.routers.paths import STUDIO_ASSET_PREFIX

#: The plugins family's door.
API_PLUGINS_DOOR = DoorDeclaration(
    name="api:plugins",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_PLUGINS_DOOR)

#: The Studio shell and its assets, read before a browser signs in.
STUDIO_DOOR = DoorDeclaration(
    name="studio",
    identity="public",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(STUDIO_DOOR)

logger = logging.getLogger(__name__)

_HASHED_ASSET_CACHE = "public, max-age=31536000, immutable"
_REVALIDATE_CACHE = "no-cache"
_NO_STORE = "no-store"
# The SPA shell (index.html) must never be pinned by a stale copy — a cached shell
# could hold dead/rotated asset hashes and desync its inline nonce from the live CSP
# header — so it is served ``no-store`` AND ``must-revalidate``.
_NO_STORE_REVALIDATE = "no-store, must-revalidate"
_INDEX_FILENAME = "index.html"
# Vite content-hashes only the files it emits under this dir (``/assets/<name>-<hash>.js``);
# a URL there is a fingerprinted bundle whose bytes never change, so it earns the
# ``immutable`` long cache. Everything else the dist ships — the stable-named vendor
# ESM and the ``public/``-copied root files (favicon / touch icon) copied verbatim at
# the same URL — must revalidate, so replacing those bytes takes effect for browsers.
_HASHED_ASSET_PREFIX = "assets/"


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def _is_static_asset_request(spa_path: str) -> bool:
    """True when the request targets a static asset — a last segment with a non-HTML file extension.

    The extension is one like ``.js``/``.css``/``.wasm``/… but not an HTML document.
    The SPA-fallback contract: an extension-bearing path is a request for a concrete
    file, so a miss is a genuine 404, NEVER the index.html shell. Serving the shell
    for a missing binary asset masks a 404 as a ``text/html`` body — a missing
    ``jq.wasm`` then fails streaming WebAssembly compilation on the ``<!do`` bytes.
    Extensionless paths (history-API deep links) keep the shell fallthrough so
    client-side routing survives a hard refresh. ``.html``/``.htm`` are excluded so
    a missing static HTML page (e.g. an OAuth callback) still degrades to the shell.
    """
    last_segment = spa_path.rsplit("/", 1)[-1]
    suffix = Path(last_segment).suffix.lower()
    return bool(suffix) and suffix not in (".html", ".htm")


# -- Registry listing (AUTHED) -----------------------------------------------
#
# A thin adapter over ``operations.plugins.list_studio_plugins``. The revalidate
# cache directive rides the success response via the adapter's ``response_headers``
# seam (an HTTP-edge caching concern), so the operation stays a plain data read.


list_studio_plugins = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_studio_plugins_op),
    door=API_PLUGINS_DOOR.name,
    path="/api/plugins",
    method="GET",
    response_headers={"cache-control": _REVALIDATE_CACHE},
    action="read",
)


# -- Plugin asset serving (PUBLIC) -------------------------------------------


@http_surface().custom_route(
    f"{STUDIO_ASSET_PREFIX}{{path:path}}",
    door=STUDIO_DOOR.name,
    methods=["GET"],
    summary="Serve a studio plugin asset",
    tags=["plugins"],
    response_model=None,
    no_body_reason="Studio plugin asset: raw bytes",
    success_media_types={"GET": ("application/octet-stream",)},
    authed=False,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=False,
        error_statuses=(404, 500),
        success_status=200,
    ),
)
async def serve_studio_asset(request: Request) -> Response:
    """Serve an integrity-pinned static asset for a studio plugin, or a 404/500 error response."""
    name = request.path_params["name"]
    rel = request.path_params["path"]
    try:
        registry = current_registry()
    except StudioPluginError as exc:
        return _error(str(exc), 500)
    plugin = registry.plugins.get(name)
    if plugin is None:
        return _error(f"unknown studio plugin: {name!r}", 404)
    try:
        target = resolve_under(plugin.dist_root, rel)
    except StudioPluginError:
        return _error("not found", 404)
    # Exclude the structured manifest on the REALPATH basename, so a
    # normalization bypass (``sub/../studio-manifest.json``) that stays under-root
    # cannot leak it.
    if target.name == STUDIO_MANIFEST_FILENAME:
        return _error("not found", 404)
    # Serve ONLY integrity-pinned assets: reachable files are exactly the ones in
    # this plugin's served-URL integrity set (the same map the import map SRI-pins
    # and the load-time byte-scan covers). An unlisted file shipped in the dist —
    # un-hashed and un-scanned — resolves under-root but is not served, so the
    # "every served byte is SRI-pinned and specifier-scanned" invariant holds.
    served_url = STUDIO_ASSET_PREFIX.format(name=name) + target.relative_to(plugin.dist_root).as_posix()
    if served_url not in plugin.integrity_by_url:
        return _error("not found", 404)
    if not target.is_file():
        return _error("not found", 404)
    return Response(
        target.read_bytes(),
        media_type=asset_content_type(target.name),
        headers={"cache-control": _REVALIDATE_CACHE},
    )


# -- SPA hosting (PUBLIC) — history fallback + static files ------------------
#
# Defined LAST in this module so its catch-all is the lowest-precedence route
# registered here (see the module docstring's ORDERING note).


def _serve_index(dist_root: Path) -> Response:
    """Serve ``index.html`` with the injected import map, a fresh CSP nonce, security headers, and no-store.

    The cache-control is ``no-store, must-revalidate``. The index path is realpath-resolved under
    the bundle root (a constant basename, so it can never escape), keeping the "every served byte
    is inside the bundle" invariant whole.
    """
    try:
        index = resolve_under(dist_root, _INDEX_FILENAME)
    except StudioPluginError:
        logger.exception("studio SPA index path escaped the dist root %s", dist_root)
        return _error("studio SPA index.html not found in the configured dist path", 500)
    if not index.is_file():
        return _error("studio SPA index.html not found in the configured dist path", 500)
    try:
        registry = current_registry()
    except StudioPluginError as exc:
        return _error(str(exc), 500)
    nonce = generate_nonce()
    try:
        html = inject_importmap(index.read_text(encoding="utf-8"), registry, nonce)
    except StudioPluginError as exc:
        return _error(str(exc), 500)
    headers = security_headers(nonce)
    headers["cache-control"] = _NO_STORE_REVALIDATE
    headers["content-type"] = HTML_CONTENT_TYPE
    return Response(html, headers=headers)


def _serve_static(dist_root: Path, rel: str, target: Path) -> Response:
    """Serve an existing static file.

    HTML files (the OAuth pages) also carry the security headers + a nonce — the app's
    ``script-src 'self'`` protection depends on the header being present here, not only on the
    fallback branch.
    """
    if target.name.lower().endswith((".html", ".htm")):
        nonce = generate_nonce()
        headers = security_headers(nonce)
        headers["cache-control"] = _NO_STORE
        headers["content-type"] = HTML_CONTENT_TYPE
        return Response(target.read_text(encoding="utf-8"), headers=headers)
    cache = _HASHED_ASSET_CACHE if rel.startswith(_HASHED_ASSET_PREFIX) else _REVALIDATE_CACHE
    return Response(
        target.read_bytes(),
        media_type=asset_content_type(target.name),
        headers={"cache-control": cache},
    )


# The Studio SPA history-fallback catch-all. Registered on this path and, at the bottom of
# this module, upgraded in place to a ``SpaFallbackRoute`` so it never matches a control-plane
# path — one spelling, shared by the registration and the upgrade.
_SPA_CATCH_ALL_PATH = "/{spa_path:path}"


@tai42_app.http.custom_route(
    _SPA_CATCH_ALL_PATH,
    door=STUDIO_DOOR.name,
    methods=["GET"],
    summary="Serve the studio SPA (history fallback + static files)",
    tags=["plugins"],
    response_model=None,
    no_body_reason="Studio SPA history fallback + static files",
    authed=False,
)
async def serve_spa(request: Request) -> Response:
    """Serve the studio SPA — history-fallback index or an existing static file — for ``spa_path``."""
    spa_path = request.path_params["spa_path"]
    dist_path = plugins_settings().studio_dist_path
    if dist_path is None:
        return _error("not found", 404)
    dist_root = Path(dist_path)
    if spa_path:
        # ``resolve_under`` realpath-resolves the target (symlinks included) and verifies
        # it stays CONTAINED within the realpath'd bundle root, so a misclassification can
        # only ever serve bundle bytes — never an arbitrary file on disk. A containment
        # failure (a traversal that escapes root, or an in-bundle symlink pointing out) is
        # logged loudly and falls through to the shell, never serving the requested bytes.
        try:
            target = resolve_under(dist_root, spa_path)
        except StudioPluginError as exc:
            logger.warning("studio SPA path %r escaped the dist root — falling through: %s", spa_path, exc)
            target = None
        # index.html always goes through injection (byte-constant serving would
        # ship it without the import map — a dead app).
        if target is not None and target.is_file() and target.name != _INDEX_FILENAME:
            return _serve_static(dist_root, spa_path, target)
        # A static-asset request (extension-bearing last segment, not .html) that did
        # not resolve to a real file is a genuine 404 — never the index.html shell.
        # This keeps missing binary assets from being masked as an HTML body.
        if _is_static_asset_request(spa_path):
            return _error("not found", 404)
    return _serve_index(dist_root)


# Hold the catch-all out of the ``/api``/``/mcp`` path spaces at the routing layer: its
# ``matches()`` returns ``Match.NONE`` there, so an unknown ``/api``/``/mcp`` path falls to the
# router's native 404 (rendered JSON by the base app's handler) and a known route keeps its
# native 405. Applied AFTER registration, keyed on the catch-all's own path.
http_surface().use_spa_fallback_route(_SPA_CATCH_ALL_PATH)
