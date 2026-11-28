"""HTTP surface for provisioning access-control keys and scopes.

The authed doors the Studio's API-keys settings tab consumes.

Routes (all AUTHED), prefixed ``/api/auth`` — each a thin adapter over an operation
in :mod:`tai42_skeleton.operations.api_keys`; no key/scope logic lives here:

- ``GET    /scopes``              — every non-public route mapping as ``{url: scope_id}``.
- ``POST   /scopes``             — map a url to a scope (optional dynamic ``pattern``).
- ``DELETE /scopes/urls``        — unmap one url (registered BEFORE ``/scopes/{scope_id}``
                                    so Starlette matches it, not the id capture).
- ``DELETE /scopes/{scope_id}``  — delete a scope; unknown (no urls) is a loud 404.
- ``GET    /routes``             — the app's own HTTP routes with each route's scope
                                    mapping (``mapped: null`` = the unassigned bucket);
                                    ``Mount`` entries excluded.
- ``GET    /public-routes``      — every route pinned to the public marker.
- ``POST   /public-routes``      — pin a url public (optional dynamic ``pattern``).
- ``DELETE /public-routes``      — unpin a public url; not-pinned is a loud 404.
- ``GET    /tokens-payload``     — every provisioned key's identity + policy (NEVER key material).
- ``POST   /api-keys``           — provision a key; the raw ``sk-…`` is returned ONCE.
- ``PUT    /api-keys/{user_id}`` — partial edit of a key's description/policy in place.
- ``DELETE /api-keys/{user_id}`` — revoke a key (immediate: next request fails to auth).
- ``POST   /claim-links``        — mint a one-time claim link that carries a key to
                                    another device (the QR onboarding leg); token once.
- ``GET    /me``                 — the caller's derived capability projection.
- ``GET    /capabilities``       — whether any configured provider can mint keys, per provider.
- ``GET    /roles``              — the role templates (name/scopes/condition/description).
- ``POST   /roles/{name}/grants``— set/remove single tag grants on a role; ADMIN-ONLY.
- ``POST   /validate-condition`` — compile (and optionally sample-evaluate) a jq condition
                                    WITHOUT persisting it (the fail-closed lock-out guard).
- ``GET    /api-keys/{user_id}/policy/versions``  — the user's policy version history; ADMIN-ONLY.
- ``POST   /api-keys/{user_id}/policy/rollback``  — re-point the enforced policy to a prior
                                    version; ADMIN-ONLY.
- ``POST   /api-keys/{user_id}/scopes``           — add/remove scopes on a key (granular; never a full replace).

The caller self-service routes (the own-key subtree under ``/api-keys``, the tokens payload,
claim-link creation, the mint capabilities, the read-only scopes listing and ``/me``) declare
``self_service=True``, from which the seeded editor/viewer ceilings derive their carve-ins; a
``secret``/``fenced`` one among them stays admin-only through its action class. ``/me`` also
declares ``any_authenticated=True``: any authenticated identity reaches it whatever the route
table maps.

Each mutating door parses and validates its body at the HTTP edge into the
operation's flat arguments (producing an explicit 400 surface), then the
operation owns the ownership rules, the enforced-store write, the cache-buster bump,
and the durable version-history record. Success bodies are ``{"data": ...}``; failures
are ``{"error": "<message>"}``. Owner-aware ownership rules and the policy-versioning
ordering are documented on the operation module.
"""

from __future__ import annotations

from typing import Any, cast

from pydantic import ValidationError
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.template import TemplatedText
from tai42_kit.doors import register_door

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.user import TaiUser
from tai42_skeleton.operations import BadRequestError, operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_json_object
from tai42_skeleton.operations.api_keys import add_scope_url as _add_scope_url_op
from tai42_skeleton.operations.api_keys import create_api_key as _create_api_key_op
from tai42_skeleton.operations.api_keys import create_claim_link as _create_claim_link_op
from tai42_skeleton.operations.api_keys import delete_scope as _delete_scope_op
from tai42_skeleton.operations.api_keys import edit_api_key as _edit_api_key_op
from tai42_skeleton.operations.api_keys import get_capabilities as _get_capabilities_op
from tai42_skeleton.operations.api_keys import get_me as _get_me_op
from tai42_skeleton.operations.api_keys import list_policy_versions as _list_policy_versions_op
from tai42_skeleton.operations.api_keys import list_public_routes as _list_public_routes_op
from tai42_skeleton.operations.api_keys import list_roles as _list_roles_op
from tai42_skeleton.operations.api_keys import list_routes as _list_routes_op
from tai42_skeleton.operations.api_keys import list_scopes as _list_scopes_op
from tai42_skeleton.operations.api_keys import list_tokens_payload as _list_tokens_payload_op
from tai42_skeleton.operations.api_keys import modify_api_key_scopes as _modify_api_key_scopes_op
from tai42_skeleton.operations.api_keys import pin_public_route as _pin_public_route_op
from tai42_skeleton.operations.api_keys import remove_scope_url as _remove_scope_url_op
from tai42_skeleton.operations.api_keys import revoke_api_key as _revoke_api_key_op
from tai42_skeleton.operations.api_keys import rollback_policy as _rollback_policy_op
from tai42_skeleton.operations.api_keys import unpin_public_route as _unpin_public_route_op
from tai42_skeleton.operations.api_keys import validate_condition as _validate_condition_op
from tai42_skeleton.operations.roles import create_role as _create_role_op
from tai42_skeleton.operations.roles import delete_role as _delete_role_op
from tai42_skeleton.operations.roles import list_role_versions as _list_role_versions_op
from tai42_skeleton.operations.roles import modify_role_grants as _modify_role_grants_op
from tai42_skeleton.operations.roles import rollback_role as _rollback_role_op
from tai42_skeleton.operations.roles import update_role as _update_role_op
from tai42_skeleton.routers.paths import AUTH_API_PREFIX

#: The keys family's door.
API_KEYS_DOOR = DoorDeclaration(
    name="api:keys",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_KEYS_DOOR)

# -- HTTP-edge body parsing --------------------------------------------------


def _require_str(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value:
        raise BadRequestError(f"{key} must be a non-empty string")
    return value


def _require_str_list(body: dict, key: str) -> list[str]:
    value = body.get(key)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise BadRequestError(f"{key} must be a list of strings")
    return value


def _opt_str(body: dict, key: str) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise BadRequestError(f"{key} must be a string")
    return value


def _opt_dict(body: dict, key: str) -> dict[str, Any] | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise BadRequestError(f"{key} must be a JSON object")
    return value


def _opt_templated_text(body: dict, key: str) -> TemplatedText | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise BadRequestError(f"{key} must be a JSON object")
    try:
        return TemplatedText.model_validate(value)
    except ValidationError as exc:
        raise BadRequestError(f"{key} is not a valid templated text: {exc}") from exc


def _opt_int(body: dict, key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    # A bool is an ``int`` subclass in Python; reject it explicitly so ``true`` is a
    # loud 400, not a silent 1.
    if not isinstance(value, int) or isinstance(value, bool):
        raise BadRequestError(f"{key} must be an integer")
    return value


# -- Extractors: raw request -> the operation's flat kwargs -------------------


async def _extract_add_scope_url(request: Request) -> dict:
    body = await read_json_object(request)
    return {
        "scope_id": _require_str(body, "scope_id"),
        "url": _require_str(body, "url"),
        "pattern": _opt_str(body, "pattern"),
    }


async def _extract_remove_scope_url(request: Request) -> dict:
    body = await read_json_object(request)
    return {"url": _require_str(body, "url")}


async def _extract_pin_public_route(request: Request) -> dict:
    body = await read_json_object(request)
    return {"url": _require_str(body, "url"), "pattern": _opt_str(body, "pattern")}


async def _extract_unpin_public_route(request: Request) -> dict:
    body = await read_json_object(request)
    return {"url": _require_str(body, "url")}


async def _extract_list_routes(request: Request) -> dict:
    # The op stays request-free: hand it the app's live route table. At runtime
    # ``request.app`` is the route-bearing Starlette app (its ``.routes`` is the live
    # table the catalog reads); the sub-MCP Mount is filtered in the op.
    return {"routes": list(request.app.routes)}


async def _extract_create_api_key(request: Request) -> dict:
    body = await read_json_object(request)
    return {
        "user_id": _require_str(body, "user_id"),
        "description": _require_str(body, "description"),
        "scopes": _require_str_list(body, "scopes"),
        "policy_data": _opt_dict(body, "policy_data"),
        "condition": _opt_templated_text(body, "condition"),
        "owner_user_id": _opt_str(body, "owner_user_id"),
    }


async def _extract_edit_api_key(request: Request) -> dict:
    # A PATCH-style partial edit: only the fields actually PRESENT in the body are
    # collected, so an absent field is preserved by the operation at its stored value
    # (distinct from an explicit ``null``/``{}``/``""`` that clears an optional gate).
    body = await read_json_object(request)
    updates: dict[str, Any] = {}
    if "description" in body:
        updates["description"] = _require_str(body, "description")
    if "scopes" in body:
        updates["scopes"] = _require_str_list(body, "scopes")
    if "policy_data" in body:
        updates["policy_data"] = _opt_dict(body, "policy_data")
    if "condition" in body:
        updates["condition"] = _opt_templated_text(body, "condition")
    return {"updates": updates}


async def _extract_key_scopes(request: Request) -> dict:
    # Granular scope edit: ``add``/``remove`` each absent → an empty list; present →
    # a strict list-of-strings (the op refuses both-empty). ``user_id`` binds by path.
    body = await read_json_object(request)
    return {
        "add": _require_str_list(body, "add") if "add" in body else [],
        "remove": _require_str_list(body, "remove") if "remove" in body else [],
    }


async def _extract_create_claim_link(request: Request) -> dict:
    body = await read_json_object(request)
    return {"api_key": _require_str(body, "api_key"), "ttl_seconds": _opt_int(body, "ttl_seconds")}


async def _extract_validate_condition(request: Request) -> dict:
    body = await read_json_object(request)
    return {
        "condition": _opt_templated_text(body, "condition"),
        "sample_context": _opt_dict(body, "sample_context"),
    }


async def _extract_rollback_policy(request: Request) -> dict:
    body = await read_json_object(request)
    version = body.get("version")
    # A bool is an ``int`` subclass in Python; reject it explicitly so ``true`` is a
    # loud 400, not a silent version 1.
    if not isinstance(version, int) or isinstance(version, bool):
        raise BadRequestError("version must be an integer")
    return {"version": version}


async def _extract_me(request: Request) -> dict:
    # Derive the caller's identity from the authenticated request so the operation stays
    # request-free. With the gate OFF there is no auth middleware (``request.user`` would
    # be unbound), so signal "no identity" and let the operation return the synthetic
    # total projection. With the gate ON the authenticated-always-allowed carve-out has
    # already guaranteed an authenticated principal here.
    if not access_control_settings().enable:
        return {"user_id": None, "effective_scopes": None, "claims": None}
    user = cast(TaiUser, request.user)
    return {
        "user_id": user.identity,
        "effective_scopes": list(request.auth.scopes),
        "claims": dict(user.token.claims),
    }


# -- Scopes ------------------------------------------------------------------


list_scopes = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_scopes_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/scopes",
    method="GET",
    action="read",
    self_service=True,
)

add_scope_url = register_operation_route(
    tai42_app,
    operation_metadata_of(_add_scope_url_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/scopes",
    method="POST",
    context_extractor=_extract_add_scope_url,
    action="write",
)

# Registered BEFORE ``/scopes/{scope_id}`` — Starlette matches routes in order, so the
# literal ``/scopes/urls`` must win over the ``{scope_id}`` capture.
remove_scope_url = register_operation_route(
    tai42_app,
    operation_metadata_of(_remove_scope_url_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/scopes/urls",
    method="DELETE",
    context_extractor=_extract_remove_scope_url,
    action="write",
)

delete_scope = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_scope_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/scopes/{{scope_id}}",
    method="DELETE",
    action="write",
)


# -- Route catalog -----------------------------------------------------------


list_routes = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_routes_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/routes",
    method="GET",
    context_extractor=_extract_list_routes,
    action="read",
)


# -- Public route pins -------------------------------------------------------


list_public_routes = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_public_routes_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/public-routes",
    method="GET",
    action="read",
)

pin_public_route = register_operation_route(
    tai42_app,
    operation_metadata_of(_pin_public_route_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/public-routes",
    method="POST",
    context_extractor=_extract_pin_public_route,
    action="write",
)

unpin_public_route = register_operation_route(
    tai42_app,
    operation_metadata_of(_unpin_public_route_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/public-routes",
    method="DELETE",
    context_extractor=_extract_unpin_public_route,
    action="write",
)


# -- Keys --------------------------------------------------------------------


list_tokens_payload = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_tokens_payload_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/tokens-payload",
    method="GET",
    action="read",
    self_service=True,
)

create_api_key = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_api_key_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/api-keys",
    method="POST",
    context_extractor=_extract_create_api_key,
    action="write",
    self_service=True,
)

edit_api_key = register_operation_route(
    tai42_app,
    operation_metadata_of(_edit_api_key_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/api-keys/{{user_id}}",
    method="PUT",
    context_extractor=_extract_edit_api_key,
    action="write",
    self_service=True,
)

revoke_api_key = register_operation_route(
    tai42_app,
    operation_metadata_of(_revoke_api_key_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/api-keys/{{user_id}}",
    method="DELETE",
    action="write",
    self_service=True,
)

create_claim_link = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_claim_link_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/claim-links",
    method="POST",
    context_extractor=_extract_create_claim_link,
    action="write",
    self_service=True,
)


# -- Mint capabilities + role templates --------------------------------------


get_capabilities = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_capabilities_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/capabilities",
    method="GET",
    action="read",
    self_service=True,
)

get_me = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_me_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/me",
    method="GET",
    context_extractor=_extract_me,
    action="read",
    self_service=True,
    any_authenticated=True,
)

# The roles listing exposes every role's raw base-tier jq condition, so it is an admin-only
# ``secret`` read — no per-tag level opens it.
list_roles = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_roles_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/roles",
    method="GET",
    action="secret",
)

# Role management is the access-control admin surface: each mutation is an admin-only
# ``fenced`` route (no per-tag level opens it), and each version-history read is a
# ``secret`` read (raw jq + audit). The action-class is the gate fence; the op-level
# ``require_admin`` is defense in depth behind it (with access control off there is no
# principal to classify, so it allows exactly as the fence does).
create_role = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_role_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/roles",
    method="POST",
    action="fenced",
)

update_role = register_operation_route(
    tai42_app,
    operation_metadata_of(_update_role_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/roles/{{name}}",
    method="PUT",
    action="fenced",
)

delete_role = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_role_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/roles/{{name}}",
    method="DELETE",
    action="fenced",
)

list_role_versions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_role_versions_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/roles/{{name}}/versions",
    method="GET",
    action="secret",
)

rollback_role = register_operation_route(
    tai42_app,
    operation_metadata_of(_rollback_role_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/roles/{{name}}/rollback",
    method="POST",
    action="fenced",
)

modify_role_grants = register_operation_route(
    tai42_app,
    operation_metadata_of(_modify_role_grants_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/roles/{{name}}/grants",
    method="POST",
    action="fenced",
)


# -- Policy condition validation --------------------------------------------


validate_condition = register_operation_route(
    tai42_app,
    operation_metadata_of(_validate_condition_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/validate-condition",
    method="POST",
    context_extractor=_extract_validate_condition,
    action="write",
)


# -- Policy version history + rollback --------------------------------------


# The policy-administration surface is admin-only: the version history is a ``secret`` read
# (a version body carries the raw jq policy), the rollback a ``fenced`` mutation. Both sit in
# the self-service own-key subtree the seeded ceilings admit; the action class is the fence.
list_policy_versions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_policy_versions_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/api-keys/{{user_id}}/policy/versions",
    method="GET",
    action="secret",
    self_service=True,
)

rollback_policy = register_operation_route(
    tai42_app,
    operation_metadata_of(_rollback_policy_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/api-keys/{{user_id}}/policy/rollback",
    method="POST",
    context_extractor=_extract_rollback_policy,
    action="fenced",
    self_service=True,
)

modify_api_key_scopes = register_operation_route(
    tai42_app,
    operation_metadata_of(_modify_api_key_scopes_op),
    door=API_KEYS_DOOR.name,
    path=f"{AUTH_API_PREFIX}/api-keys/{{user_id}}/scopes",
    method="POST",
    context_extractor=_extract_key_scopes,
    action="write",
    self_service=True,
)
