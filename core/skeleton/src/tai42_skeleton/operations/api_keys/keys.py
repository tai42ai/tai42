"""Key CRUD + claim-link doors: list payloads, create/edit/modify-scopes/revoke, claim link."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from tai42_contract.access_control import AccessCondition
from tai42_contract.accounts.errors import LastAdminError
from tai42_contract.secrets import SecretText
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.access_control import api_key_lifecycle, management
from tai42_skeleton.access_control.claim_links import ClaimLinkError
from tai42_skeleton.access_control.claim_links import create_claim_link as _create_claim_link
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.user import DeploymentPrincipalAdminError
from tai42_skeleton.operations._authority import owner_of, require_owned_by_caller, resolve_caller
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
)
from tai42_skeleton.operations.response_models.api_keys import (
    ApiKeyCreateResult,
    ClaimLinkResult,
    RevokeAck,
    ScopesUpdateAck,
    TokenPayloadList,
    UserUpdateAck,
)

from . import ownership
from .models import (
    _DISABLED_CODE,
    _DISABLED_MESSAGE,
    ApiKeyCreate,
    ApiKeyEdit,
    ClaimLinkCreate,
    KeyScopesModify,
    NonEmptyText,
)
from .ownership import _record_policy_version


@operation(summary="List api-key token payloads", tags=["access-control"], response_model=TokenPayloadList)
async def list_tokens_payload() -> list[dict[str, Any]]:
    """Every provisioned key's identity + policy (NEVER key material).

    Non-admin callers see ONLY the keys they own (management/listing owner home); admin sees every key.
    """
    # OFF: access control disabled → no provisioned keys; the honest empty list,
    # never a store read under the synthetic admin.
    if not access_control_settings().enable:
        return []
    caller = await resolve_caller()
    payload = await management.get_all_existing_tokens_payload()
    if not caller.is_admin:
        payload = [p for p in payload if owner_of(p.get("policy_data")) == caller.principal]
    # Attach each key's PRINCIPAL (its owner) so the listing shows who a key belongs to.
    principals = {p["user_id"]: p for p in await management.list_principals()}
    for row in payload:
        owner = owner_of(row.get("policy_data"))
        principal = principals.get(owner) if owner is not None else None
        row["principal"] = (
            {"user_id": principal["user_id"], "kind": principal["kind"], "display_name": principal["display_name"]}
            if principal is not None
            else None
        )
    return payload


@operation(
    summary="Create an api key",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, ForbiddenError, NotSupportedError],
    request_model=ApiKeyCreate,
    response_model=ApiKeyCreateResult,
)
async def create_api_key(
    user_id: NonEmptyText,
    description: NonEmptyText,
    scopes: list[str],
    policy_data: dict[str, Any] | None,
    condition: AccessCondition,
    owner_user_id: str | None,
) -> dict[str, Any]:
    """Provision a key, returning ``{"api_key", "key_fingerprint"}``.

    The raw ``sk-…`` ``api_key`` is surfaced ONCE; ``key_fingerprint`` is the key's immutable per-mint
    identity a caller binds a hook against so the binding survives only this exact mint.
    """
    # OFF: access control disabled → refuse the mint with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    caller = await resolve_caller()
    # Every key belongs to a principal; the ownerless option is gone. Ownership is exactly
    # one level deep — a key cannot mint keys for other principals unless its principal is
    # admin.
    if not caller.is_admin:
        # A non-admin owned key is a LEAF credential (not a principal), so it cannot mint
        # at all; a non-admin principal may mint only keys owned by ITSELF, capped to its
        # own scopes.
        if caller.owner_claim is not None:
            raise ForbiddenError("an owned API key may not mint API keys")
        if owner_user_id is not None and owner_user_id != caller.caller_id:
            raise ForbiddenError("a non-admin caller may only create keys owned by itself")
        owner_user_id = caller.caller_id
        ownership._check_scope_subset(caller, scopes)
    elif owner_user_id is None:
        # Admin: default to the admin's OWN principal (the owner behind an admin key, else
        # the admin session's own id); an admin may also name a service principal.
        owner_user_id = caller.principal

    if owner_user_id is None:
        # Unreachable with the gate on: ``resolve_caller`` binds a caller id (it raises
        # otherwise), so the owner resolves to a real id. A defensive loud guard.
        raise ForbiddenError("the acting principal could not be resolved for the mint's owner")

    try:
        raw_key, committed_body, key_fingerprint = await api_key_lifecycle.add_user_api_key(
            user_id=user_id,
            description=description,
            scopes=scopes,
            policy_data=policy_data,
            condition=condition,
            owner_user_id=owner_user_id,
        )
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    # Store-first: ``add_user_api_key`` has written the policy to the enforced store
    # (the authority), invalidated the policy cache, and returned the exact body it
    # committed; record that body as durable PG history. A store failure above raised
    # before this, so the history is not touched.
    await _record_policy_version(user_id, committed_body)
    return {"api_key": raw_key, "key_fingerprint": key_fingerprint}


def _read_key_edit(updates: dict[str, Any]) -> dict[str, Any]:
    """The fields present in ``updates``, each read as :class:`ApiKeyEdit` declares it; a 400 names what it refuses."""
    try:
        edit = ApiKeyEdit.model_validate(updates)
    except ValidationError as exc:
        raise BadRequestError(f"invalid edit: {refusals_text(ApiKeyEdit, exc, given=updates)}") from exc
    return {field: getattr(edit, field) for field in edit.model_fields_set}


@operation(
    summary="Edit an api key",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, ConflictError, ForbiddenError, NotFoundError, NotSupportedError],
    request_model=ApiKeyEdit,
    response_model=UserUpdateAck,
)
async def edit_api_key(user_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    """A PATCH-style partial edit: only the fields present in ``updates`` are overwritten.

    A field absent is preserved at its stored value, so saving a description or scope change never silently
    drops an authorization ``condition`` or ``policy_data`` gate. ``updates`` is the sparse set of present
    fields (a single dict rather than flattened params, so "field absent" stays distinct from "field is
    ``null``" — the partial-edit semantics a flat signature cannot express); a field a key does not have is
    refused by its name.

    Every refusal comes before the first write, but one. The policy is saved first, then its history, and
    the description last, on the key's identity record: a record lost in between is a 409 that says the
    rest was saved. After a server error, the same edit sent again completes it.
    """
    # OFF: access control disabled → refuse the edit with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    updates = _read_key_edit(updates)
    caller = await resolve_caller()
    # Ownership + owner-claim immutability pre-checks (reads the stored body once when a
    # check needs it).
    await ownership._authorize_key_edit(caller, user_id, updates)

    policy_updates = {field: value for field, value in updates.items() if field != "description"}
    if "description" in updates:
        # Read outside the ``try``: a fault of the identity store is no fault of the request.
        state = await management.api_key_state(user_id)
        try:
            api_key_lifecycle.refuse_undescribable(user_id, state)
        except ValueError as exc:
            raise BadRequestError(str(exc)) from exc
    updated = await _edit_key_policy(user_id, **policy_updates)
    # Store-first: the edit has landed in the enforced store (which invalidated the policy
    # cache) and returned the exact committed body; record it as a new PG version (see
    # ``_record_policy_version``).
    await _record_policy_version(user_id, updated)
    if "description" in updates and not await api_key_lifecycle.write_key_description(user_id, updates["description"]):
        raise ConflictError(
            f"user id {user_id!r} lost its identity record while the edit ran: the description is not saved, "
            "the rest of the edit was; send the edit again to see what the key takes now"
        )
    return {"user_id": user_id, "updated": True}


async def _edit_key_policy(user_id: str, **updates: Any) -> dict[str, Any]:
    """Write a partial key edit to the enforced store; return the committed body.

    An unknown scope is a 400, an edit that would leave no enabled admin principal or make the
    deployment's own principal an admin a 409, and an unprovisioned ``user_id`` a 404.
    """
    try:
        updated = await api_key_lifecycle.edit_user_payload(user_id=user_id, **updates)
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    except (LastAdminError, DeploymentPrincipalAdminError) as exc:
        raise ConflictError(str(exc)) from exc
    if not updated:
        raise NotFoundError(f"user not found: {user_id!r}")
    return updated


def _reject_add_duplicates(add: list[str]) -> None:
    """Refuse a scope repeated WITHIN one add list — it would be appended to the stored set twice."""
    duplicates = sorted({scope for scope in add if add.count(scope) > 1})
    if duplicates:
        raise BadRequestError(f"scopes repeated within add: {duplicates}")


@operation(
    summary="Add/remove scopes on an api key",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, ConflictError, ForbiddenError, NotFoundError, NotSupportedError],
    request_model=KeyScopesModify,
    response_model=ScopesUpdateAck,
)
async def modify_api_key_scopes(
    user_id: str, add: list[str] | None = None, remove: list[str] | None = None
) -> dict[str, Any]:
    """Add and/or remove named scopes on a key's stored scope set without replacing the whole set.

    The new set keeps the stored order, drops the removed scopes, then appends the additions in the given
    order. A plain read-merge-write with NO new locking: two simultaneous edits of one key can lose one
    (accepted for this surface).
    """
    add = add or []
    remove = remove or []
    _reject_add_duplicates(add)
    # OFF: access control disabled → refuse the write with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    if not add and not remove:
        raise BadRequestError("nothing to change: provide scopes to add or remove")
    caller = await resolve_caller()
    ownership.refuse_owned_key_grant_change(caller)
    stored_body = await management.get_policy_body(user_id)
    if stored_body is None:
        raise NotFoundError(f"user not found: {user_id!r}")
    if not caller.is_admin:
        # A non-admin account may edit only a key it owns, and may only ADD scopes ⊆ its own
        # (removing scopes never widens authority, so it carries no subset gate).
        if owner_of(stored_body.get("policy_data")) != caller.principal:
            raise ForbiddenError("you may only edit API keys you own")
        ownership._check_scope_subset(caller, add)
    stored_scopes = list(stored_body.get("scopes") or [])
    already_present = sorted(set(add) & set(stored_scopes))
    if already_present:
        raise BadRequestError(f"scopes already present on the key: {already_present}")
    absent = sorted(set(remove) - set(stored_scopes))
    if absent:
        raise NotFoundError(f"scopes not present on the key: {absent}")
    removed = set(remove)
    new = [scope for scope in stored_scopes if scope not in removed] + add
    # Store-first, byte-parallel to ``edit_api_key``: the edit lands in the enforced store
    # (invalidating the policy cache) and returns the committed body, then the durable
    # version record (incl. the ``updated`` None → 404 re-check).
    updated = await _edit_key_policy(user_id, scopes=new)
    await _record_policy_version(user_id, updated)
    return {"user_id": user_id, "updated": True, "scopes": new}


@operation(
    summary="Revoke an api key",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, ForbiddenError, NotFoundError, NotSupportedError],
    response_model=RevokeAck,
)
async def revoke_api_key(user_id: str) -> dict[str, Any]:
    """Revoke a key: once this answers success, the key's next request fails to auth.

    A revoke that answers an error may leave the key working for up to the lifetime of the
    policy cache, 60 seconds by default; the same revoke sent again finishes it.

    Deletes the key record, its enforced policy row, and its live context; the user's ``ac_policy`` version
    history is deliberately NOT touched (it belongs to the identity, so a key later re-created
    for the same ``user_id`` resumes that history).
    """
    # OFF: access control disabled → refuse the revoke with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    caller = await resolve_caller()
    if not caller.is_admin:
        # A non-admin may revoke only a key it owns.
        await require_owned_by_caller(caller, user_id)
    try:
        revoked = await api_key_lifecycle.revoke_api_key(user_id)
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    if not revoked:
        raise NotFoundError(f"user not found: {user_id!r}")
    return {"user_id": user_id, "revoked": True}


@operation(
    summary="Create a one-time claim link for an API key",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, ForbiddenError, NotSupportedError],
    request_model=ClaimLinkCreate,
    response_model=ClaimLinkResult,
)
async def create_claim_link(api_key: SecretText, ttl_seconds: int | None) -> dict[str, Any]:
    """Mint a one-time claim link that carries ``api_key`` to another device (the QR onboarding leg).

    The submitted key is resolved through the gate's own verifier chain and the caller must own it
    (or be admin) per the module's ownership rule; the response returns the claim token ONCE plus a
    fragment-carrier path on the declared hosted-UI login page (``/login#claim=<token>`` by default)
    and an expiry.

    Accepted oracle (deliberate, not an oversight): an unresolvable key answers 400 and a
    valid-but-not-yours key answers 403, so an authenticated caller can tell a live key
    from garbage. This adds NO capability the ``/api/auth/me`` carve-out does not already
    grant a caller holding a candidate key. The uniform-404 no-oracle rule governs the
    unauthenticated EXCHANGE surface, never this authed creation.
    """
    # OFF: access control disabled → refuse the claim-link mint with a named,
    # machine-readable reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    caller = await resolve_caller()
    try:
        return await _create_claim_link(
            api_key=api_key,
            caller_id=caller.caller_id,
            caller_is_admin=caller.is_admin,
            caller_principal=caller.principal,
            ttl_seconds=ttl_seconds,
        )
    except ClaimLinkError as exc:
        # The store raises 400 (unresolvable key / bad ttl) or 403 (not the caller's key);
        # map each to the operation error the adapter renders at that status.
        if exc.status == 403:
            raise ForbiddenError(exc.message) from exc
        raise BadRequestError(exc.message) from exc
