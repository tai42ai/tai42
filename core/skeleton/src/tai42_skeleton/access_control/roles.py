"""Roles: the versioned role store and the LIVE assignment of a role to a principal.

A role is an operator-authored, versioned permission set under two layers. Layer 1 is a
KEPT base-tier jq security ceiling carried on ``condition``; Layer 2 is the editable
per-tag ACCESS LEVEL map ``grants`` (feature-group tag → ``none``/``read``/``write``). A
stored role (:class:`StoredRole`) may hold no map of its own: it then serves every grantable
tag of the served surface at its base tier's level.
Enforcement INTERSECTS the two with the route action-class fence, fail-closed. The
ceilings are constants and the grantable tags come from the served route surface
(:mod:`~tai42_skeleton.access_control.role_surface`).

Roles are LIVE: a user's enforced policy carries a role-name POINTER
(``policy_data[ROLE_POINTER_KEY]``, never the policy condition), and enforcement resolves
the role's CURRENT grant map at request time — an edit to a role changes every holder's
reach on their next request. Roles are stored under the generic
:class:`~tai42_contract.versioning.VersionedStore` as ``kind="role"`` — a view mirroring
:class:`~tai42_skeleton.access_control.policy_store.AcPolicyStore` and
:class:`~tai42_skeleton.presets.store.PresetStoreView`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import ValidationError, field_validator
from tai42_contract.access_control.models import AccessPolicy, RoleDefinition
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning import VersionedStore, VersionedStoreTransaction
from tai42_contract.versioning.errors import DocumentExistsError, DocumentNotFoundError
from tai42_contract.versioning.models import DocumentRecord, DocumentVersion
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.access_control import management, policy_version
from tai42_skeleton.access_control.owed_completions import EnforcementNotRefreshedError, PolicyHistoryNotWrittenError
from tai42_skeleton.access_control.policy_store import ac_policy_store
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import is_admin_policy
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone, hold_named_files
from tai42_skeleton.template.stored_refs import condition_template_refs
from tai42_skeleton.versioning.restore_checks import (
    AfterRestoreOutcome,
    RestoredLive,
    register_after_restore,
    register_configuration_reader,
)

if TYPE_CHECKING:
    from tai42_skeleton.access_control.principals_mixin import PrincipalGuard

_KIND = "role"

# The reserved, permanent role name: undeletable, unrenamable, non-downgradable — its jq
# base stays ``None`` and it is ``allow_all`` (the per-tag pass skipped), so an admin can
# never be locked out of the control plane from either direction.
RESERVED_ADMIN_ROLE = "admin"

# The seeded role the deployment's own principal is created under: never an administrator.
EDITOR_ROLE = "editor"

# The policy_data key holding a user's LIVE role pointer — the role NAME whose CURRENT
# grant map governs the user, resolved per request. It is orthogonal metadata read ONLY
# for the grant lookup: it is NEVER routed through the policy condition (which would
# collide with the ``is_admin_policy`` discriminator), and an ``allow_all``/admin policy carries
# no pointer so that discriminator holds byte-for-byte.
ROLE_POINTER_KEY = "role"


class StoredRole(RoleDefinition):
    """A role as the store holds it.

    ``grants`` ``None`` is a role with no map of its own: it serves every grantable feature tag of
    the served surface at its base tier's level
    (:func:`~tai42_skeleton.access_control.role_surface.served_grants`).
    """

    grants: dict[str, Literal["none", "read", "write"]] | None

    @field_validator("grants")
    @classmethod
    def _check_grants(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return None if value is None else super()._check_grants(value)


class RoleStoreView:
    """Typed role view delegating to a generic :class:`VersionedStore` under ``kind="role"``.

    The body is a :class:`StoredRole` dump, written and read as stored.
    """

    def __init__(self, store: VersionedStore) -> None:
        """Wrap the generic versioned ``store`` this view reads and writes roles through."""
        self._store = store

    async def seed(self, name: str, body: dict[str, Any]) -> bool:
        """Create the role only if it does not exist (idempotent create-only).

        Returns ``True`` when a new role was created, ``False`` when one already existed
        and was left untouched (an operator edit survives a re-seed).

        Concurrent-boot safe: replicas seeding the same role at once converge on ONE
        active row — the store's create ABSORBS the live-duplicate conflict rather than
        raising a unique violation, so the losing replica takes the ``False`` branch
        quietly, with no spurious duplicate-key ERROR in the server log.
        """
        try:
            await self._store.create(_KIND, name, body)
        except DocumentExistsError:
            return False
        else:
            return True

    async def create(self, name: str, body: dict[str, Any], tx: VersionedStoreTransaction | None = None) -> None:
        """Create a brand-new role.

        Raises ``DocumentExistsError`` on a name collision (the caller maps it to a loud
        409). Runs within ``tx`` when one is supplied.
        """
        await self._store.create(_KIND, name, body, tx=tx)

    async def update(self, name: str, body: dict[str, Any], tx: VersionedStoreTransaction | None = None) -> None:
        """Persist an edit as a NEW version (versioned history + rollback come free).

        Raises ``DocumentNotFoundError`` when the role does not exist (loud 404). Runs
        within ``tx`` when one is supplied.
        """
        await self._store.save_version(_KIND, name, body, tx=tx)

    async def delete(self, name: str, tx: VersionedStoreTransaction | None = None) -> None:
        """Hard-delete the active role and its version rows.

        Raises ``DocumentNotFoundError`` when the role does not exist. Runs within ``tx``
        when one is supplied.
        """
        await self._store.delete(_KIND, name, tx=tx)

    async def rename(self, name: str, new_name: str) -> DocumentRecord:
        """Re-key the role, moving its whole history untouched."""
        return await self._store.rename(_KIND, name, new_name)

    async def list_versions(self, name: str) -> list[DocumentVersion]:
        """The version history of role ``name``."""
        return await self._store.list_versions(_KIND, name)

    async def get_version(
        self, name: str, version: int, tx: VersionedStoreTransaction | None = None
    ) -> DocumentVersion:
        """The immutable body of one version.

        Runs within ``tx`` when one is supplied, so a rollback's before/after reads ride
        the transaction's connection.
        """
        return await self._store.get_version(_KIND, name, version, tx=tx)

    async def rollback(self, name: str, version: int, tx: VersionedStoreTransaction | None = None) -> DocumentRecord:
        """Restore an earlier ``version`` as a new active version. Runs within ``tx`` when supplied."""
        return await self._store.rollback(_KIND, name, version, tx=tx)

    async def get_active_body(
        self, name: str, *, tx: VersionedStoreTransaction | None = None, for_update: bool = False
    ) -> dict[str, Any]:
        """The active body of role ``name``.

        Raises ``DocumentNotFoundError`` when the role does not exist. Passed a ``tx`` the
        read rides that transaction's connection (no second pooled connection while the
        transaction is open); with ``for_update=True`` it row-locks the active role so a
        read-modify-write serializes against a concurrent edit — the lock needs the
        transaction, so ``for_update`` requires ``tx``.
        """
        return await self._store.get_active_body(_KIND, name, tx=tx, for_update=for_update)

    async def list_roles(self) -> list[dict[str, Any]]:
        """Every role's active body as stored, a full ``StoredRole``-shaped dict.

        Each dict is ``{name, description, scopes, condition, base_tier, allow_all, grants}``.
        """
        records = await self._store.list(_KIND)
        roles: list[dict[str, Any]] = []
        for record in records:
            body = await self._store.get_active_body(_KIND, record.name)
            body = {**body, "name": record.name}
            roles.append(body)
        return roles


def role_store() -> RoleStoreView:
    """Build the active role view over the generic versioned store."""
    from tai42_skeleton.versioning import versioned_store

    return RoleStoreView(versioned_store())


def hold_role_condition_files(
    name: str, condition: Mapping[str, Any] | None, error: Callable[[str], Exception]
) -> AbstractAsyncContextManager[None]:
    """Hold the stored files role ``name``'s ``condition`` names through the block.

    Entering raises ``error`` where a file named is no stored file or not shared with everyone.
    """
    return hold_files_shared_with_everyone([(f"role {name}", condition_template_refs(condition))], error)


def _role_configuration(record: DocumentRecord, body: dict[str, Any]) -> tuple[str, list[TemplateRef]]:
    """A restored role as a configuration: its name as a refusal prints it, and the files its ``condition`` names.

    A ``condition`` that is no templated text raises ``ValueError`` naming each refusal, quoting no value.
    """
    try:
        refs = condition_template_refs(body.get("condition"))
    except ValidationError as exc:
        raise ValueError(refusals_text(TemplatedText, exc)) from exc
    return f"role {record.name}", refs


register_configuration_reader(_KIND, _role_configuration)


async def _bind_restored_roles(_restored: RestoredLive) -> AfterRestoreOutcome:
    """Move the policy version once a restore of roles has committed: it governs their holders from the next request."""
    await policy_version.record_policy_change()
    return AfterRestoreOutcome()


register_after_restore(_KIND, _bind_restored_roles)


@asynccontextmanager
async def role_write_transaction(
    released_after_bump: AsyncExitStack | None = None,
) -> AsyncIterator[VersionedStoreTransaction]:
    """One versioned-store transaction for a role-definition write; the policy version is bumped after commit.

    A raise inside the body rolls the transaction back and propagates before the bump, so a
    rolled-back write invalidates nothing. The bump makes every holder's next request read
    the role's committed grants. ``released_after_bump`` is closed once the transaction has
    committed and the policy version is bumped, or the bump raised: a hold the body enters on it
    spans the commit and its invalidation and nothing after them.
    """
    from tai42_skeleton.versioning import versioned_store

    async with versioned_store().transaction() as tx:
        yield tx
    try:
        await policy_version.bump_policy_version()
    finally:
        if released_after_bump is not None:
            await released_after_bump.aclose()


async def _active_role_body(role_name: str) -> dict[str, Any]:
    """Role ``role_name``'s active body; an unknown role raises ``KeyError`` (loud)."""
    try:
        return await role_store().get_active_body(role_name)
    except DocumentNotFoundError as exc:
        raise KeyError(f"unknown role: {role_name!r}") from exc


async def role_exists(role_name: str) -> bool:
    """Whether a role named ``role_name`` is stored."""
    try:
        await _active_role_body(role_name)
    except KeyError:
        return False
    return True


def _assignable_role(role_name: str, body: Mapping[str, Any]) -> StoredRole:
    """``body`` as the role an assignment copies; a non-``allow_all`` role with no condition raises ``ValueError``."""
    role = StoredRole(**body)
    # Fail-closed guard on the admin discriminator: a non-allow_all role MUST carry a
    # base-tier condition. A role carrying ``condition=None`` would assign a
    # condition-free ["*"] policy that ``is_admin_policy`` reads as FULL ADMIN — the role
    # pointer is orthogonal metadata the discriminator ignores. Only the reserved
    # allow_all admin role is legitimately condition-free; refuse to mint an admin-shaped
    # policy from any other role rather than silently escalate it.
    if not role.allow_all and role.condition is None:
        raise ValueError(
            f"role {role_name!r} is not allow_all yet carries no base-tier condition; assigning it would "
            "produce a condition-free ['*'] policy the admin discriminator misreads as full admin — refusing"
        )
    return role


async def _role_held_as_read(role_name: str, body: dict[str, Any], holds: AsyncExitStack) -> dict[str, Any]:
    """Role ``role_name``'s active body with the stored files its condition names held on ``holds``.

    ``body`` is the role as first read. Its files are held, then the role is read again: two
    reads that agree are the body copied, its files kept held; a role changed between them has
    its new body's files held and is read again, until two reads agree. A body naming no file
    holds nothing and is not read again.
    """
    while refs := condition_template_refs(body.get("condition")):
        async with AsyncExitStack() as hold:
            await hold.enter_async_context(hold_named_files(refs))
            again = await _active_role_body(role_name)
            if again == body:
                await holds.enter_async_context(hold.pop_all())
                return body
        body = again
    return body


async def _assign_role(
    guard: PrincipalGuard, holds: AsyncExitStack, user_id: str, role_name: str, first_read: dict[str, Any]
) -> dict[str, Any]:
    """Write role ``role_name`` as ``user_id``'s policy under ``guard``; answer the body written.

    ``first_read`` is the role as read before the guard. The stored files the role's condition
    names are held on ``holds`` and the role is read again under the hold (:func:`_role_held_as_read`);
    a minted api key's id raises ``ValueError``, a non-``allow_all`` role on the last enabled admin
    principal :class:`~tai42_contract.accounts.errors.LastAdminError`, nothing written.
    """
    role = _assignable_role(role_name, await _role_held_as_read(role_name, first_read, holds))
    existing = await guard.policy_body(user_id)
    if existing is not None and management.is_minted_policy(existing):
        # A key's own row is a credential's policy, never a principal's: assigning a role to
        # it would leave the key's fingerprint and owner on a "principal" enforced as that
        # owner's key.
        raise ValueError(f"user id {user_id!r} is an api key's id; a role is assigned to a principal, never to a key")
    policy_data = dict((existing or {}).get("policy_data") or {})
    if role.allow_all:
        policy_data.pop(ROLE_POINTER_KEY, None)
    else:
        policy_data[ROLE_POINTER_KEY] = role_name
    committed = {
        "scopes": list(role.scopes),
        "policy_data": policy_data,
        "condition": role.condition.model_dump() if role.condition is not None else None,
    }
    await guard.refuse_if_last_admin(user_id, committed)
    await guard.write_policy(user_id, committed)
    return committed


async def apply_role(user_id: str, role_name: str, *, change: str | None = None) -> None:
    """Assign role ``role_name`` to ``user_id``'s ENFORCED policy (LIVE semantics), last-admin guarded.

    Writes the ``scopes`` + the role's ``condition`` (overwritten whole, so a
    re-assignment never strands a prior role's condition) AND the role-name POINTER
    merged into the user's existing ``policy_data`` — preserving the disabled marker and key
    ownership. It does NOT freeze a grant-map COPY: enforcement resolves the role's
    CURRENT grants through the pointer, so a later role edit retro-applies.

    An ``allow_all``/admin role carries NO pointer (its per-tag pass is skipped, and the
    absent pointer keeps the ``is_admin_policy`` discriminator intact) — a stale pointer
    from a prior non-admin role is dropped on the admin assignment.

    Runs in one advisory-locked guard transaction: the stored files the role's condition
    names are held from inside the guard through the commit and its policy-version bump,
    and the role is read again under the hold, the copy being a body two reads agree on;
    the policy row is read ``FOR UPDATE``, a non-``allow_all`` role on the last enabled admin
    principal raises :class:`~tai42_contract.accounts.errors.LastAdminError` with nothing
    written, and the row is written (created when absent, so the bootstrap owner and every
    admin-created or invited user never stay on the empty ``AccessPolicy()`` default). The
    policy's version history is written after the holds are released. Raises ``KeyError`` on an
    unknown role (loud), and ``ValueError`` when ``user_id`` is a minted api key's id (a role
    belongs to a principal). With ``change`` — the landed change's words —, a failed bump raises
    :class:`~tai42_skeleton.access_control.owed_completions.EnforcementNotRefreshedError` and a
    failed history write
    :class:`~tai42_skeleton.access_control.owed_completions.PolicyHistoryNotWrittenError`, the role
    standing; without it each step's own error propagates.
    """
    first_read = await _active_role_body(role_name)
    _assignable_role(role_name, first_read)

    async def write(guard: PrincipalGuard, holds: AsyncExitStack) -> dict[str, Any]:
        return await _assign_role(guard, holds, user_id, role_name, first_read)

    committed = await management.write_principal_policy_held(
        access_control_store().principal_guard_txn(),
        write,
        unrefreshed=None if change is None else lambda exc: EnforcementNotRefreshedError(user_id, change, exc),
    )
    try:
        await ac_policy_store().write(user_id, committed)
    except Exception as exc:
        if change is None:
            raise
        raise PolicyHistoryNotWrittenError(user_id, change, exc) from exc


async def principal_roles(user_ids: Sequence[str]) -> dict[str, str | None]:
    """The role each principal holds, read in one query.

    :data:`RESERVED_ADMIN_ROLE` when its own policy is admin-shaped, else its role pointer,
    else ``None`` (a policy not written from a role template). A user id with no principal
    is absent from the result.
    """
    policies = await access_control_store().principal_policies(user_ids)
    result: dict[str, str | None] = {}
    for user_id, body in policies.items():
        if is_admin_policy(AccessPolicy(**body), None):
            result[user_id] = RESERVED_ADMIN_ROLE
            continue
        pointer = body["policy_data"].get(ROLE_POINTER_KEY)
        result[user_id] = pointer if isinstance(pointer, str) and pointer else None
    return result


def rows_with_roles[R: Mapping[str, Any]](
    rows: Iterable[R], role_by_principal: Mapping[str, str | None]
) -> list[tuple[R, str | None]]:
    """Each principal row paired with the role :func:`principal_roles` read for it.

    A principal removed between the row read and the role read is gone: its row has no pair.
    """
    return [(row, role_by_principal[row["user_id"]]) for row in rows if row["user_id"] in role_by_principal]


async def create_under_role[P: (dict[str, Any], dict[str, Any] | None)](
    user_id: str, role: str, create: Callable[[PrincipalGuard], Awaitable[P]]
) -> P:
    """Insert ``user_id``'s principal row with ``create`` and apply ``role`` in one guarded transaction.

    The role is read and refused as :func:`apply_role` refuses it before any write; a raise inside
    the transaction rolls both back. ``create`` answers ``None`` when there is nothing to create:
    then nothing is written and ``None`` is returned. A failed version bump or history write after
    the commit raises its completion-owed error, both landed. A release of the files the role's
    policy names that raises after the commit is logged: the write stands and is answered. Returns
    the created row.
    """
    change = f"created with the role {role}"
    first_read = await _active_role_body(role)
    _assignable_role(role, first_read)

    async def write(guard: PrincipalGuard, holds: AsyncExitStack) -> tuple[P, dict[str, Any]] | None:
        principal = await create(guard)
        if principal is None:
            return None
        return principal, await _assign_role(guard, holds, user_id, role, first_read)

    written = await management.write_principal_policy_held(
        access_control_store().principal_guard_txn(),
        write,
        unrefreshed=lambda exc: EnforcementNotRefreshedError(user_id, change, exc),
    )
    if written is None:
        return cast(P, None)
    principal, committed = written
    try:
        await ac_policy_store().write(user_id, committed)
    except Exception as exc:
        raise PolicyHistoryNotWrittenError(user_id, change, exc) from exc
    return principal
