"""The marketplace HTTP surface — ``/api/marketplace/*`` (all AUTHED).

Thin adapters over the operations in ``tai42_skeleton.operations.marketplace``,
``tai42_skeleton.operations.marketplace_address`` and ``tai42_skeleton.operations.connector_vendor_app``:

* ``GET  /api/marketplace/search``                 — proxy the registry search (multi-value ``tags``).
* ``GET  /api/marketplace/plugins/{ns}/{name}``    — one listing's detail composed with its versions.
* ``GET  /api/marketplace/categories``             — the controlled category vocabulary.
* ``GET  /api/marketplace/kinds``                  — the controlled item-kind vocabulary.
* ``GET  /api/marketplace/installed``              — the installed inventory (per-row compat + update
  availability).
* ``POST /api/marketplace/install/preview``        — resolve a candidate install/update's routes, no side effects.
* ``POST /api/marketplace/install``                — install a plugin by ref, or an MCP server from its address.
* ``POST /api/marketplace/discover``               — look an MCP server's sign-in up by its address, no side effects.
* ``PUT|GET|DELETE /api/marketplace/items/{item}/connectors/{connector}/vendor-app`` — the vendor app of an
  installed item's connector; ``GET …/vendor-app/discovery`` — its sign-in services.
* ``POST /api/marketplace/uninstall``              — uninstall a plugin by ref.
* ``POST /api/marketplace/update``                 — update a plugin to a newer/named version.
* ``POST /api/marketplace/upgrade-all``            — upgrade every installed plugin to its latest
  compatible version (a per-ref report, never a batch abort).
* ``GET  /api/marketplace/advisories``             — the cached advisory snapshot for installed plugins.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.

Security model: install/uninstall/update/upgrade-all mutate the running
environment by design
(they run arbitrary third-party code) and are scope-guardable through the existing
scopes mechanism like any other route; the operations also carry
``authority_changing`` so they are off the default projected MCP tool surface. The
registry is reached OUTBOUND only — this is a server-side proxy, so Studio needs no
second origin. A registry that cannot be reached or answers garbage is a failed
UPSTREAM dependency of this proxying surface, so it maps to a 502 Bad Gateway (a
500 would blame this server; a 503 would falsely promise that a retry fixes it) —
the translation lives in the operations layer.

The advisory poll is the ONE background outbound call the feature makes and is a
documented, default-on setting (``MARKETPLACE_ADVISORIES_POLL``); the app registers its
lifecycle at construction, and it runs exactly where this module's advisories door is
served.

The search route reads its whitelisted query facets at the HTTP edge (``tags`` is
multi-value and must survive as repeated params, which the adapter's plain
query-param parse would collapse), so it uses a context extractor; the other reads
take path params or none, and the three writes parse their small JSON body through
the adapter's request-model parse.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import DiscoverAddressRequest, VendorAppRequest
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.connectors.oauth.redirect import compute_deployment_origin
from tai42_skeleton.model_refusals import validation_error_fields
from tai42_skeleton.operations import BadRequestError, operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_json_object
from tai42_skeleton.operations.connector_vendor_app import delete_vendor_app as _delete_vendor_app_op
from tai42_skeleton.operations.connector_vendor_app import discover_vendor_app as _discover_vendor_app_op
from tai42_skeleton.operations.connector_vendor_app import get_vendor_app as _get_vendor_app_op
from tai42_skeleton.operations.connector_vendor_app import put_vendor_app as _put_vendor_app_op
from tai42_skeleton.operations.marketplace import marketplace_advisories as _marketplace_advisories_op
from tai42_skeleton.operations.marketplace import marketplace_categories as _marketplace_categories_op
from tai42_skeleton.operations.marketplace import marketplace_install as _marketplace_install_op
from tai42_skeleton.operations.marketplace import marketplace_install_preview as _marketplace_install_preview_op
from tai42_skeleton.operations.marketplace import marketplace_installed as _marketplace_installed_op
from tai42_skeleton.operations.marketplace import marketplace_kinds as _marketplace_kinds_op
from tai42_skeleton.operations.marketplace import marketplace_plugin_detail as _marketplace_plugin_detail_op
from tai42_skeleton.operations.marketplace import marketplace_search as _marketplace_search_op
from tai42_skeleton.operations.marketplace import marketplace_uninstall as _marketplace_uninstall_op
from tai42_skeleton.operations.marketplace import marketplace_update as _marketplace_update_op
from tai42_skeleton.operations.marketplace import marketplace_upgrade_all as _marketplace_upgrade_all_op
from tai42_skeleton.operations.marketplace_address import marketplace_discover as _marketplace_discover_op

#: The marketplace family's door.
API_MARKETPLACE_DOOR = DoorDeclaration(
    name="api:marketplace",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run",),
    studio_page="marketplace",
    owner=__name__,
)
register_door(API_MARKETPLACE_DOOR)

# The single-valued search facets forwarded to the registry; ``tags`` is handled
# separately as a multi-value param. Unknown query params are ignored (they never
# reach the registry).
_SEARCH_SINGLE_PARAMS = ("q", "kind", "category", "namespace", "tier", "contract", "sort", "page", "page_size")


async def _extract_search(request: Request) -> dict[str, Any]:
    """Derive the search operation's flat facet kwargs from the query string.

    ``tags`` is read with ``getlist`` so repeated ``tags`` params survive as a list
    (the adapter's default query-param parse would keep only the last); every other
    whitelisted facet is single-valued, and absent facets are simply omitted so the
    operation's defaults apply.
    """
    params = request.query_params
    kwargs: dict[str, Any] = {}
    for key in _SEARCH_SINGLE_PARAMS:
        value = params.get(key)
        if value is not None:
            kwargs[key] = value
    tags = params.getlist("tags")
    if tags:
        kwargs["tags"] = tags
    return kwargs


marketplace_search = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_search_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/search",
    method="GET",
    context_extractor=_extract_search,
    action="read",
)

marketplace_plugin_detail = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_plugin_detail_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/plugins/{ns}/{name}",
    method="GET",
    action="read",
)

marketplace_categories = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_categories_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/categories",
    method="GET",
    action="read",
)

marketplace_kinds = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_kinds_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/kinds",
    method="GET",
    action="read",
)

marketplace_installed = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_installed_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/installed",
    method="GET",
    action="read",
)

marketplace_install = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_install_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/install",
    method="POST",
    action="fenced",
)

marketplace_install_preview = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_install_preview_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/install/preview",
    method="POST",
    # A POST that mutates nothing, but part of the privileged install flow and it
    # surfaces other installed plugins' route ownership — fenced like the install it
    # previews (a POST route cannot be the grantable read class regardless).
    action="fenced",
)

marketplace_uninstall = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_uninstall_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/uninstall",
    method="POST",
    action="fenced",
)

marketplace_update = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_update_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/update",
    method="POST",
    action="fenced",
)

marketplace_upgrade_all = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_upgrade_all_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/upgrade-all",
    method="POST",
    # Fenced like install/uninstall/update: the batch mutation must never be
    # weaker-gated than the single-plugin install it repeats per ref.
    action="fenced",
)

marketplace_advisories = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_advisories_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/advisories",
    method="GET",
    action="read",
)


# -- The look-up of an address and the vendor app of an installed item's connector --------------


async def _extract_discover(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    try:
        req = DiscoverAddressRequest.model_validate(body)
    except ValidationError as exc:
        raise BadRequestError("invalid request body", extra={"fields": validation_error_fields(exc)}) from exc
    return {"address": req.address, "origin": compute_deployment_origin(request)}


async def _extract_put_vendor_app(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    try:
        req = VendorAppRequest.model_validate(body)
    except ValidationError as exc:
        # Field paths + error types only — never the rejected input values (the body carries a secret).
        raise BadRequestError("invalid request body", extra={"fields": validation_error_fields(exc)}) from exc
    return {
        "item": request.path_params["item"],
        "connector": request.path_params["connector"],
        "client_id": req.client_id,
        "client_secret": req.client_secret.get_secret_value() if req.client_secret is not None else None,
        "token_endpoint_auth_method": req.token_endpoint_auth_method,
        "issuer": req.issuer,
    }


async def _extract_vendor_app_discovery(request: Request) -> dict[str, Any]:
    return {
        "item": request.path_params["item"],
        "connector": request.path_params["connector"],
        "origin": compute_deployment_origin(request),
    }


_VENDOR_APP_PATH = "/api/marketplace/items/{item}/connectors/{connector}/vendor-app"

marketplace_discover = register_operation_route(
    tai42_app,
    operation_metadata_of(_marketplace_discover_op),
    door=API_MARKETPLACE_DOOR.name,
    path="/api/marketplace/discover",
    method="POST",
    context_extractor=_extract_discover,
    # A POST that persists nothing, but it reaches out to an address on an administrator's word.
    action="fenced",
)

put_vendor_app = register_operation_route(
    tai42_app,
    operation_metadata_of(_put_vendor_app_op),
    door=API_MARKETPLACE_DOOR.name,
    path=_VENDOR_APP_PATH,
    method="PUT",
    context_extractor=_extract_put_vendor_app,
    action="fenced",
)

get_vendor_app = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_vendor_app_op),
    door=API_MARKETPLACE_DOOR.name,
    path=_VENDOR_APP_PATH,
    method="GET",
    action="fenced",
)

delete_vendor_app = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_vendor_app_op),
    door=API_MARKETPLACE_DOOR.name,
    path=_VENDOR_APP_PATH,
    method="DELETE",
    action="fenced",
)

discover_vendor_app = register_operation_route(
    tai42_app,
    operation_metadata_of(_discover_vendor_app_op),
    door=API_MARKETPLACE_DOOR.name,
    path=f"{_VENDOR_APP_PATH}/discovery",
    method="GET",
    context_extractor=_extract_vendor_app_discovery,
    action="fenced",
)
