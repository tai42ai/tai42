"""The admin-only role-management operations over the versioned role store.

They cover create / edit / delete / version history / rollback.

Every mutation validates the grant map BEFORE persisting (fail-closed), guards the
reserved permanent ``admin`` role (block-downgrade + block-delete), rejects deleting a
role still assigned to any principal, bumps the policy version so the LIVE grant caches
miss, and appends a who/before→after audit record. These routes live under ``/api/auth``
(the control-plane gate admin-gates them); the op-level ``require_admin`` is defense in
depth. With access control off it, like every other rule, allows: there is no principal
to classify and the surface is already reachable by anyone.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AsyncExitStack
from typing import Any, Literal, cast, get_args

from pydantic import BaseModel, Field
from tai42_contract.access_control import UNIVERSAL_SCOPE
from tai42_contract.access_control.models import RoleDefinition
from tai42_contract.template import TemplatedText
from tai42_contract.versioning import VersionedStoreTransaction
from tai42_contract.versioning.errors import DocumentExistsError, DocumentNotFoundError, DocumentVersionNotFoundError
from tai42_kit.utils.data.jq_util import compile_check

from tai42_skeleton.access_control.role_audit import role_audit
from tai42_skeleton.access_control.role_surface import editor_jq, grantable_feature_tags, viewer_jq
from tai42_skeleton.access_control.roles import (
    RESERVED_ADMIN_ROLE,
    ROLE_POINTER_KEY,
    hold_role_condition_files,
    role_store,
    role_write_transaction,
)
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.operations._authority import require_admin, resolve_caller
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from tai42_skeleton.operations.response_models.roles import RoleDeleted, RoleVersionsView

# The base-tier jq a NEW role inherits from its ``base_tier`` — resolved SERVER-SIDE from
# the seeded builders, NEVER accepted as raw jq from the operator. ``admin`` is reserved
# (its base is ``None``/``allow_all``, not operator-authored). Built per call because the
# ceilings include the registered accounts providers' self-service routes.
_BASE_TIER_BUILDERS = {"editor": editor_jq, "viewer": viewer_jq}

_GrantLevel = Literal["none", "read", "write"]
_GrantMap = dict[str, _GrantLevel]
_GRANT_LEVELS = frozenset(get_args(_GrantLevel))


class RoleCreate(BaseModel):
    """The create-role request body: the grant map + base tier the operator authors.

    The base-tier jq is resolved server-side (no raw jq surface).
    """

    name: str
    description: str = ""
    base_tier: str
    grants: dict[str, _GrantLevel] = Field(default_factory=dict)


class RoleUpdate(BaseModel):
    """The edit-role request body: only the per-tag grant map + description are editable.

    The base-tier jq / base_tier are seed-fixed and rejected on any change attempt. Both fields are
    omit-means-keep — an absent ``grants`` (``None``) preserves the stored grant map (it is never
    silently wiped), and an absent ``description`` preserves the stored description.
    """

    grants: dict[str, _GrantLevel] | None = None
    description: str | None = None


class RoleRollback(BaseModel):
    """The rollback request body: the target ``version`` to re-point the role to."""

    version: int


class RoleGrantsModify(BaseModel):
    """The upsert/remove-grants request body.

    ``upsert`` writes a tag → level (the one sanctioned overwrite), ``remove`` drops tags. At least
    one must be non-empty; a tag may not appear in both.
    """

    upsert: dict[str, _GrantLevel] = Field(default_factory=dict)
    remove: list[str] = Field(default_factory=list)


def _validate_grants(grants: Mapping[str, str]) -> None:
    """Reject a grant on a non-grantable tag or a LEVEL outside ``_GrantLevel``.

    A non-grantable tag is a nonexistent one or one with no route a level opens (every route
    admin-only, self-service or public, by ``role_reach``). A loud 400 so a typo'd or
    un-openable tag, or a bad level, can never be persisted as dead access. The level check lives
    here because model validation does NOT run on every path (a context_extractor route skips it,
    and the api_tools/MCP projection calls the op function directly).
    """
    grantable = grantable_feature_tags()
    unknown = sorted(tag for tag in grants if tag not in grantable)
    if unknown:
        raise BadRequestError(
            f"grant tag(s) are not grantable feature groups (nonexistent, or no route of theirs is "
            f"opened by a level: admin-only, self-service or public): {unknown}"
        )
    bad_levels = sorted(f"{tag}={level!r}" for tag, level in grants.items() if level not in _GRANT_LEVELS)
    if bad_levels:
        raise BadRequestError(f"grant level(s) must be one of {sorted(_GRANT_LEVELS)}: {bad_levels}")


async def _resolved_create(name: str, description: str, base_tier: str, grants: Mapping[str, str]) -> RoleDefinition:
    if name == RESERVED_ADMIN_ROLE:
        raise ForbiddenError("the 'admin' role is reserved and permanent; it cannot be created or replaced")
    if base_tier not in _BASE_TIER_BUILDERS:
        raise BadRequestError(
            f"base_tier must be one of {sorted(_BASE_TIER_BUILDERS)} (admin is reserved); got {base_tier!r}"
        )
    _validate_grants(grants)
    condition = _BASE_TIER_BUILDERS[base_tier]()
    # Belt-and-suspenders lock-out guard: the resolved base jq compiles cleanly (a
    # non-compiling base would deny every request the role governs). The grant LEVELS are
    # already the validated ``none``/``read``/``write`` Literal (the request model / the
    # RoleDefinition validator enforce it), so the cast only re-narrows the value type.
    await compile_check(condition)
    try:
        return RoleDefinition(
            name=name,
            description=description,
            base_tier=base_tier,
            scopes=[UNIVERSAL_SCOPE],
            grants=cast("_GrantMap", dict(grants)),
            condition=TemplatedText(content=condition),
        )
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc


@operation(
    summary="Create a role",
    tags=["access-control"],
    authority_changing=True,
    errors=[BadRequestError, ForbiddenError, ConflictError],
    request_model=RoleCreate,
    response_model=RoleDefinition,
)
async def create_role(name: str, description: str, base_tier: str, grants: dict[str, str]) -> dict[str, Any]:
    """Create an operator-authored role.

    Admin-only; validates the grant map + base tier before persist; 409 on a name collision. Bumps
    the policy version and audits.
    """
    caller = await resolve_caller()
    require_admin(caller)
    role = await _resolved_create(name, description, base_tier, grants)
    body = role.model_dump()
    # Atomic unit of work: the role create and its audit append commit together, so a
    # live role can never exist without its audit record. The Redis version bump follows
    # strictly AFTER the commit.
    try:
        async with role_write_transaction() as tx:
            await role_store().create(name, body, tx=tx)
            await role_audit().record(name, "create", caller.caller_id, None, body, tx=tx)
    except DocumentExistsError as exc:
        raise ConflictError(f"role already exists: {name!r}") from exc
    return body


@operation(
    summary="Edit a role's grant map",
    tags=["access-control"],
    authority_changing=True,
    errors=[BadRequestError, ForbiddenError, NotFoundError],
    request_model=RoleUpdate,
    response_model=RoleDefinition,
)
async def update_role(name: str, grants: dict[str, str] | None, description: str | None) -> dict[str, Any]:
    """Edit a role's per-tag grant map + description (the base-tier jq is seed-fixed, not editable here).

    Admin-only; guards the reserved ``admin`` role and the block-downgrade of any allow_all role.
    Both inputs are omit-means-keep — an absent ``grants``/``description`` preserves the stored
    value, so a description-only edit never wipes the grant map. Validates a supplied grant map
    before persist; LIVE — the edit changes every holder's reach on their next request via the
    policy-version bump. Audits.
    """
    caller = await resolve_caller()
    require_admin(caller)
    if name == RESERVED_ADMIN_ROLE:
        raise ForbiddenError("the 'admin' role is reserved and permanent; it cannot be edited (block-downgrade)")
    if grants is not None:
        _validate_grants(grants)
    # The locking read, the compute, the edit, and the audit append all ride ONE
    # transaction on ONE connection: the ``before`` read row-locks the active role so two
    # concurrent edits serialize (no lost update, and the audit ``before`` is the truly
    # current body), and no role edit holds a second pooled connection. The version bump
    # follows the commit.
    async with role_write_transaction() as tx:
        try:
            before = await role_store().get_active_body(name, tx=tx, for_update=True)
        except DocumentNotFoundError as exc:
            raise NotFoundError(f"unknown role: {name!r}") from exc
        existing = RoleDefinition(**before)
        if existing.allow_all:
            raise ForbiddenError("an allow_all role cannot be narrowed (block-downgrade)")
        updated = existing.model_copy(
            update={
                "grants": existing.grants if grants is None else dict(grants),
                "description": existing.description if description is None else description,
            }
        )
        body = updated.model_dump()
        await role_store().update(name, body, tx=tx)
        await role_audit().record(name, "edit", caller.caller_id, before, body, tx=tx)
    return body


@operation(
    summary="Set/remove single tag grants on a role",
    tags=["access-control"],
    authority_changing=True,
    errors=[BadRequestError, ForbiddenError, NotFoundError],
    request_model=RoleGrantsModify,
    response_model=RoleDefinition,
)
async def modify_role_grants(
    name: str, upsert: dict[str, str] | None = None, remove: list[str] | None = None
) -> dict[str, Any]:
    """Set (upsert) and/or remove single tag grants on a role WITHOUT replacing the whole map.

    Admin-only; guards the reserved ``admin`` role and the block-downgrade of any allow_all role.
    ``upsert`` overwrites a tag's level (the one sanctioned overwrite); a ``remove`` tag absent from
    the stored map is a loud 404. Validates the merged map before persist; LIVE via the
    policy-version bump. Audits as ``edit``.
    """
    upsert = upsert or {}
    remove = remove or []
    if not upsert and not remove:
        raise BadRequestError("nothing to change: provide 'upsert' and/or 'remove'")
    overlap = sorted(tag for tag in remove if tag in upsert)
    if overlap:
        raise BadRequestError(f"tag(s) cannot be in both upsert and remove: {overlap}")
    caller = await resolve_caller()
    require_admin(caller)
    if name == RESERVED_ADMIN_ROLE:
        raise ForbiddenError("the 'admin' role is reserved and permanent; it cannot be edited (block-downgrade)")
    # One transaction on one connection, exactly as ``update_role``: the ``before`` read
    # row-locks the active role (concurrent edits serialize, the audit ``before`` is the truly
    # current body), and no mutation holds a second pooled connection. The bump follows commit.
    async with role_write_transaction() as tx:
        try:
            before = await role_store().get_active_body(name, tx=tx, for_update=True)
        except DocumentNotFoundError as exc:
            raise NotFoundError(f"unknown role: {name!r}") from exc
        existing = RoleDefinition(**before)
        if existing.allow_all:
            raise ForbiddenError("an allow_all role cannot be narrowed (block-downgrade)")
        merged = cast("dict[str, str]", dict(existing.grants))
        absent = sorted(tag for tag in remove if tag not in merged)
        if absent:
            raise NotFoundError(f"tag(s) not present on role {name!r}: {absent}")
        for tag in remove:
            del merged[tag]
        merged.update(upsert)
        _validate_grants(merged)
        updated = existing.model_copy(update={"grants": merged})
        body = updated.model_dump()
        await role_store().update(name, body, tx=tx)
        await role_audit().record(name, "edit", caller.caller_id, before, body, tx=tx)
    return body


@operation(
    summary="Delete a role",
    tags=["access-control"],
    authority_changing=True,
    destructive=True,
    errors=[ForbiddenError, NotFoundError, ConflictError],
    response_model=RoleDeleted,
)
async def delete_role(name: str) -> dict[str, Any]:
    """Delete a role.

    Admin-only; the reserved ``admin`` role is undeletable; a role still assigned to any principal
    (its LIVE pointer held by any policy) is rejected loudly so a holder can never be orphaned.
    Bumps the version and audits.
    """
    caller = await resolve_caller()
    require_admin(caller)
    if name == RESERVED_ADMIN_ROLE:
        raise ForbiddenError("the 'admin' role is reserved and permanent; it cannot be deleted")
    # The assigned-role guard reads a DIFFERENT store (``access_control_store``) that cannot
    # ride the versioned-store transaction, so it runs BEFORE the transaction opens: inside
    # it would pin a SECOND pooled connection for the whole tx (a pool-exhaustion deadlock
    # risk under concurrent deletes if the two stores share a pool), and it gains no
    # consistency from the tx anyway — the role-row lock does not lock policy rows.
    assigned = await access_control_store().count_policies_with_role(name, pointer_key=ROLE_POINTER_KEY)
    if assigned > 0:
        raise ConflictError(f"role {name!r} is assigned to {assigned} principal(s); reassign them before deleting")
    # The locking read, the delete, and the audit append all ride ONE transaction on ONE
    # connection: the ``before`` read row-locks the active role so the audit records the
    # truly current body and the delete cannot race a concurrent edit, and the mutation
    # holds no second pooled connection. The version bump follows the commit.
    async with role_write_transaction() as tx:
        try:
            before = await role_store().get_active_body(name, tx=tx, for_update=True)
        except DocumentNotFoundError as exc:
            raise NotFoundError(f"unknown role: {name!r}") from exc
        await role_store().delete(name, tx=tx)
        await role_audit().record(name, "delete", caller.caller_id, before, None, tx=tx)
    return {"name": name, "deleted": True}


@operation(
    summary="A role's version history + audit trail",
    tags=["access-control"],
    errors=[ForbiddenError, NotFoundError],
    response_model=RoleVersionsView,
)
async def list_role_versions(name: str) -> dict[str, Any]:
    """The role's append-only version history plus its who/when/before→after audit trail.

    Admin-only. A store-less deployment keeps no history, so the read is an empty pair.
    """
    caller = await resolve_caller()
    require_admin(caller)
    from tai42_kit.db import component_store_configured

    from tai42_skeleton.db import SKELETON_COMPONENT

    if not component_store_configured(SKELETON_COMPONENT):
        return {"versions": [], "audit": []}
    try:
        versions = await role_store().list_versions(name)
    except DocumentNotFoundError as exc:
        raise NotFoundError(f"unknown role: {name!r}") from exc
    audit = await role_audit().list_events(name)
    return {"versions": [v.model_dump() for v in versions], "audit": [a.model_dump() for a in audit]}


@operation(
    summary="Roll a role back to a version",
    tags=["access-control"],
    authority_changing=True,
    destructive=True,
    errors=[BadRequestError, ForbiddenError, NotFoundError],
    request_model=RoleRollback,
    response_model=RoleDefinition,
)
async def rollback_role(name: str, version: int) -> dict[str, Any]:
    """Re-point a role's active version to a prior one (LIVE — holders follow on their next request).

    Admin-only; the reserved ``admin`` role has no editable history. A target version whose
    ``condition`` names a stored template id the store lacks, or a stored file not shared with
    everyone, is refused (400) and nothing is re-pointed. Bumps the version and audits.
    """
    caller = await resolve_caller()
    require_admin(caller)
    if name == RESERVED_ADMIN_ROLE:
        raise ForbiddenError("the 'admin' role is reserved and permanent; it has no editable history")
    # The target-version read, the locking read, the re-point and the audit append all ride
    # ONE transaction on ONE connection. ``after`` is the target version's (immutable) body;
    # the stored files its condition names are held from their check, before the role's row
    # lock, through the commit and its bump — the record-then-row order every hold of a role's
    # files takes.
    # ``before`` is the active body captured (and row-locked) BEFORE the re-point so the audit
    # records the truly current body and the re-point cannot race a concurrent edit.
    async with AsyncExitStack() as file_hold, role_write_transaction(released_after_bump=file_hold) as tx:
        try:
            after = (await role_store().get_version(name, version, tx=tx)).body
        except DocumentVersionNotFoundError as exc:
            await _locked_active_body(name, tx)
            raise NotFoundError(f"role {name!r} has no version {version}") from exc
        await file_hold.enter_async_context(hold_role_condition_files(name, after.get("condition"), BadRequestError))
        before = await _locked_active_body(name, tx)
        await role_store().rollback(name, version, tx=tx)
        await role_audit().record(name, "rollback", caller.caller_id, before, after, tx=tx)
    return after


async def _locked_active_body(name: str, tx: VersionedStoreTransaction) -> dict[str, Any]:
    """Role ``name``'s active body, its row locked in ``tx``; an unknown role is a ``404``."""
    try:
        return await role_store().get_active_body(name, tx=tx, for_update=True)
    except DocumentNotFoundError as exc:
        raise NotFoundError(f"unknown role: {name!r}") from exc
