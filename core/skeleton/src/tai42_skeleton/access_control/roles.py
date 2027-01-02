"""Roles: the stored role, its versioned store, and the role each principal holds.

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

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from pydantic import field_validator
from tai42_contract.access_control.models import AccessPolicy, RoleDefinition
from tai42_contract.versioning import VersionedStore, VersionedStoreTransaction
from tai42_contract.versioning.errors import DocumentExistsError
from tai42_contract.versioning.models import DocumentRecord, DocumentVersion

from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import is_admin_policy

_KIND = "role"

# The reserved, permanent role name: undeletable, unrenamable, non-downgradable — its jq
# base stays ``None`` and it is ``allow_all`` (the per-tag pass skipped), so an admin can
# never be locked out of the control plane from either direction.
RESERVED_ADMIN_ROLE = "admin"

# The seeded role the deployment's own principal is created under: never an administrator.
EDITOR_ROLE = "editor"


class StoredRole(RoleDefinition):
    """A role as the store holds it.

    ``grants`` ``None`` is a role with no map of its own: it serves every grantable feature tag of
    the served surface at its base tier's level
    (:func:`~tai42_skeleton.access_control.role_surface.served_grants`).
    """

    grants: dict[str, Literal["none", "read", "write"]] | None  # pyright: ignore[reportIncompatibleVariableOverride] - a stored role may hold no map

    @field_validator("grants")
    @classmethod
    def _check_grants(  # pyright: ignore[reportIncompatibleMethodOverride] - checks the wider field above
        cls, value: dict[str, str] | None
    ) -> dict[str, str] | None:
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
    from tai42_skeleton.versioning.store import versioned_store

    return RoleStoreView(versioned_store())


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
