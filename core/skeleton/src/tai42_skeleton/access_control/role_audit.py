"""The append-only role-edit audit trail.

Every role mutation (create / edit / delete / rollback) appends a who/action/
before→after record. It rides the generic :class:`VersionedStore` under
``kind="role_audit"`` (name = the role name), each event an appended version — a
SEPARATE kind from the role itself, so a role's audit survives a hard delete of the
role. The WHEN is the version's own ``created_at``; the WHO + before→after are the event
body, each role in it as it was served when the event was recorded: a role with no grant map
of its own serves another map once the served routes change, and the event does not. An
audit-write failure PROPAGATES loudly — a security surface never silently drops an audit
entry.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.versioning import VersionedStore, VersionedStoreTransaction
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_contract.versioning.models import DocumentVersion

from tai42_skeleton.access_control.role_surface import served_role_body
from tai42_skeleton.versioning.restore_checks import register_history_only

_KIND = "role_audit"

register_history_only(_KIND)


class RoleAuditView:
    """Typed append-only audit view over the generic versioned store."""

    def __init__(self, store: VersionedStore) -> None:
        """Wrap the generic versioned ``store`` as the typed audit view."""
        self._store = store

    async def record(
        self,
        role_name: str,
        action: str,
        actor: str | None,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        tx: VersionedStoreTransaction | None = None,
    ) -> None:
        """Append one audit event over the stored role bodies ``before`` and ``after``, each kept as served now.

        Creates the role's first version or appends a later one: the first event for a role
        name inserts version 1, every later event appends. Raises loudly on any store fault.
        Runs the append within ``tx`` when one is supplied, so the audit commits or rolls back
        atomically with the role mutation it records.
        """
        event = {
            "action": action,
            "actor": actor,
            "before": None if before is None else served_role_body(before),
            "after": None if after is None else served_role_body(after),
        }
        try:
            await self._store.get_active_body(_KIND, role_name, tx=tx)
        except DocumentNotFoundError:
            await self._store.create(_KIND, role_name, event, tx=tx)
            return
        await self._store.save_version(_KIND, role_name, event, tx=tx)

    async def list_events(self, role_name: str) -> list[DocumentVersion]:
        """Return every audit event for ``role_name``, each version carrying its ``created_at`` timestamp.

        Empty when the role has never been mutated.
        """
        try:
            return await self._store.list_versions(_KIND, role_name)
        except DocumentNotFoundError:
            return []


def role_audit() -> RoleAuditView:
    """Build the active audit view over the generic versioned store."""
    from tai42_skeleton.versioning.store import versioned_store

    return RoleAuditView(versioned_store())
