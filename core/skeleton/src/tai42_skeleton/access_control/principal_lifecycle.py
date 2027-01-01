"""Principal lifecycle: a principal's create, the deployment's own seed, disable and re-enable, and removal.

Each change runs under the advisory-locked principal guard. A step owed after the commit of a
create, a role given, a disable, a re-enable or a removal that fails raises its completion-owed error.
The accounts providers reach these through :class:`SkeletonAccountsAdminServices`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final, Literal

from tai42_contract.access_control import OWNER_USER_ID_CLAIM, acting_principal
from tai42_contract.access_control.models import AddedPrincipalKind
from tai42_contract.accounts import OwnedChoice

from tai42_skeleton.access_control import api_key_lifecycle, management, policy_version, roles
from tai42_skeleton.access_control.owed_completions import (
    EnforcementNotRefreshedError,
    OwnedKeysNotRevokedError,
    PolicyHistoryNotWrittenError,
)
from tai42_skeleton.access_control.policy_rows import ACCOUNT_ANCHOR_CLAIM, new_account_anchor
from tai42_skeleton.access_control.policy_store import ac_policy_store
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import (
    DEPLOYMENT_PRINCIPAL,
    DeploymentPrincipalRemovalError,
)
from tai42_skeleton.media_formats.store import remove_conversions_of
from tai42_skeleton.operations.limits.store import person_limits_store

if TYPE_CHECKING:
    from tai42_skeleton.access_control.principals_mixin import PrincipalGuard

_DELETE_OWNED_KEY_POLICIES_SQL: Final = "DELETE FROM access_control_policies WHERE policy_data ->> %s = %s"


async def create_principal(
    user_id: str,
    *,
    kind: AddedPrincipalKind,
    display_name: str,
    created_by: str | None,
    role: str,
) -> dict[str, Any]:
    """Create a principal row and apply its role in one guarded transaction: both land or neither.

    An id may be one a removed principal bore, and nothing of that principal works for this one: the
    policy rows of keys it left, and its notifications feed, are deleted with the create, so none is this
    principal's; this principal's own anchor is a new one, so nothing bound to the former runs as this
    one; and while the former's end is not done, or a session of it still stands, what it owned still
    stands under the id, so the create is refused.

    That refusal and a duplicate ``user_id`` raise ``ValueError``; the rest as
    :func:`~tai42_skeleton.access_control.roles.create_under_role`. Returns the created principal row.
    """
    # The end's modules read the ownership registry off the app, whose server imports this module.
    from tai42_skeleton.channels.notifications_sink import remove_identity_feed
    from tai42_skeleton.ownership.end_rows import open_ends_on
    from tai42_skeleton.sessions.store import owner_has_sessions_on

    async def create(guard: PrincipalGuard) -> dict[str, Any]:
        created = await guard.create_principal(user_id, kind, display_name, created_by)
        if await open_ends_on(guard.connection, user_id) or await owner_has_sessions_on(guard.connection, user_id):
            raise ValueError(f"principal {user_id!r} was removed and its end is not yet complete")
        await guard.connection.execute(_DELETE_OWNED_KEY_POLICIES_SQL, (OWNER_USER_ID_CLAIM, user_id))
        # A row there already is an api key's own: the role's assignment refuses its id.
        if await guard.policy_body(user_id) is None:
            anchored = {ACCOUNT_ANCHOR_CLAIM: new_account_anchor()}
            await guard.write_policy(user_id, {"scopes": [], "policy_data": anchored, "condition": None})
            await remove_identity_feed(user_id)
        return created

    return await roles.create_under_role(user_id, role, create)


async def seed_deployment_principal(role: str) -> bool:
    """Create the deployment's own principal row under ``role`` unless it exists; answer whether it was created.

    Idempotent create-only: under the principal guard, a row present is left as it is, its policy
    untouched; an absent one lands with its role in one transaction, the rest as
    :func:`~tai42_skeleton.access_control.roles.create_under_role`. Concurrent seeds serialise on the
    guard's lock, so exactly one creates.
    """

    async def create(guard: PrincipalGuard) -> dict[str, Any] | None:
        if await guard.read(DEPLOYMENT_PRINCIPAL) is not None:
            return None
        return await guard.create_deployment_principal()

    return await roles.create_under_role(DEPLOYMENT_PRINCIPAL, role, create) is not None


async def revoke_owned_keys(user_id: str) -> None:
    """Revoke every api key ``user_id`` owns.

    The owned keys' revocation after a principal delete commits. Owned keys are walked from the
    management/listing home (``policy_data``'s ``OWNER_USER_ID_CLAIM``); each revoke touches the identity provider
    (Redis) and so cannot join the guarded delete transaction. Running it AFTER that
    transaction commits keeps the last-admin count and the row delete atomic (a refusal rolls
    back with nothing revoked): the owned-key policy rows carry their own fingerprint and
    owner claim, so the listing still finds them once the principal's own unfingerprinted row
    is gone, and a revoke of an already-orphaned key is idempotent.
    """
    for entry in await management.get_all_existing_tokens_payload():
        owner = (entry.get("policy_data") or {}).get(OWNER_USER_ID_CLAIM)
        if owner == user_id:
            await api_key_lifecycle.revoke_api_key(entry["user_id"])


async def set_principal_disabled(
    user_id: str, disabled: bool, *, credential_write: Callable[[], Awaitable[None]] | None = None
) -> None:
    """Flip a principal's disabled state under the advisory-locked guard, then refresh enforcement.

    A disable of the last enabled admin principal raises
    :class:`~tai42_contract.accounts.errors.LastAdminError` with nothing written; a
    re-enable needs no count. A disable is the principal's end: what it holds is listed under
    the guard and the end refused as :func:`~tai42_skeleton.ownership.principal_end.list_principal_end`
    refuses it, nothing written; its record is written with the change, and the end is completed
    after the commit (:func:`~tai42_skeleton.ownership.end_steps.complete_end`). A disable of a
    disabled principal lists nothing and writes no record. A re-enable ends every act on the principal
    not done, each with what its steps are found to have done, in its transaction. The guard writes
    both the authoritative ``access_control_principals.disabled`` column and its
    ``policy_data['disabled']`` projection in one transaction. ``credential_write``, the provider's
    write of its own credential's disabled state, is awaited in that transaction after the principal's
    change is written; its raise rolls the change back and propagates. After the transaction commits,
    the policy version is bumped, so the change takes effect on the next request, the committed body is written into
    the policy's version history, and the end is completed. The first of them to fail raises, and
    nothing after it runs in this call: the bump as :class:`EnforcementNotRefreshedError`, the
    history write as :class:`PolicyHistoryNotWrittenError`, the end's completion as
    :func:`~tai42_skeleton.ownership.end_steps.complete_end` names it, the end left to the
    ownership completer. Raises ``KeyError`` when the principal (or its policy row) is absent.
    """
    # The end's modules read the ownership registry off the app, whose server imports this module.
    from tai42_skeleton.ownership.end_steps import close_open_ends, complete_end
    from tai42_skeleton.ownership.principal_end import OpenedEnd, list_principal_end, record_principal_end

    opened: OpenedEnd | None = None
    async with access_control_store().principal_guard_txn() as guard:
        if disabled:
            await guard.refuse_if_last_admin(user_id)
            standing = await guard.read(user_id)
            if standing is not None and standing["disabled"]:
                committed = await guard.set_disabled(user_id, True)
            else:
                listed = await list_principal_end(guard, user_id, "disabled")
                committed = await guard.set_disabled(user_id, True)
                opened = await record_principal_end(guard, listed)
        else:
            committed = await guard.set_disabled(user_id, False)
            await close_open_ends(guard.connection, user_id)
        if credential_write is not None:
            await credential_write()
    change: Literal["disabled", "enabled"] = "disabled" if disabled else "enabled"
    try:
        await policy_version.bump_policy_version()
    except Exception as exc:
        raise EnforcementNotRefreshedError(user_id, change, exc) from exc
    try:
        await ac_policy_store().write(user_id, committed)
    except Exception as exc:
        raise PolicyHistoryNotWrittenError(user_id, change, exc) from exc
    if opened is not None:
        await complete_end(opened.row, opened.holder)


async def refuse_removals(user_ids: Collection[str], owned: OwnedChoice | None) -> None:
    """Raise what refuses the removal of ``user_ids`` together under the one choice ``owned``; write nothing.

    Each is judged as :func:`delete_principal` judges it, the others gone with it: an administrator among
    them is no enabled admin left and receives nothing. An id with no principal has no end to refuse.
    """
    # The end's modules read the ownership registry off the app, whose server imports this module.
    from tai42_skeleton.ownership.principal_end import refuse_principal_removal

    async with access_control_store().principal_guard_txn() as guard:
        for user_id in user_ids:
            if await guard.read(user_id) is None:
                continue
            await guard.refuse_if_last_admin(user_id, leaving=user_ids)
            await refuse_principal_removal(guard, user_id, owned, leaving=user_ids)


async def delete_principal(user_id: str, owned: OwnedChoice | None, *, person: str | None = None) -> None:
    """Delete a principal's policy row and principal row under the advisory-locked guard, then revoke owned keys.

    Deleting the last enabled admin principal raises
    :class:`~tai42_contract.accounts.errors.LastAdminError` with nothing written. The delete is
    the principal's end: what it holds is listed under the guard and the end refused as
    :func:`~tai42_skeleton.ownership.principal_end.list_principal_end` refuses it, nothing written;
    its record is written with the delete. ``owned`` says whether the team things and shared connections
    the principal owns are kept, each passing to the administrator performing the removal, or deleted;
    ``None``, no choice made, stands for a principal that owns none. The guard deletes both rows in
    one transaction, with the principal's own media conversions and, where ``person`` is given,
    ``person``'s per-person settings override, so all go together or not at all. After it commits,
    the policy version is bumped, so the principal and every key it owned are refused from the next
    request, the owned keys are revoked (see :func:`revoke_owned_keys`), and the end is completed
    (:func:`~tai42_skeleton.ownership.end_steps.complete_end`). The first of them to fail raises,
    and nothing after it runs in this call: the bump as :class:`EnforcementNotRefreshedError`, the
    keys' revocation as :class:`OwnedKeysNotRevokedError`, the end's completion as ``complete_end``
    names it, the end left to the ownership completer. The principal is expected to EXIST: a missing
    policy row or principal row is an invariant breach and raises ``KeyError`` (loud) rather than
    proceeding silently. The deployment's own principal, the identity the stdio transport serves as,
    is never removed: its removal raises
    :class:`~tai42_skeleton.access_control.user.DeploymentPrincipalRemovalError`, nothing written.
    """
    # The end's modules read the ownership registry off the app, whose server imports this module.
    from tai42_skeleton.ownership.end_steps import complete_end
    from tai42_skeleton.ownership.principal_end import list_principal_end, record_principal_end

    if user_id == DEPLOYMENT_PRINCIPAL:
        raise DeploymentPrincipalRemovalError
    async with access_control_store().principal_guard_txn() as guard:
        await guard.refuse_if_last_admin(user_id)
        listed = await list_principal_end(guard, user_id, "removed", owned)
        policy_existed, principal_existed = await guard.delete(user_id)
        if not policy_existed:
            raise KeyError(f"cannot remove policy for unknown principal: {user_id!r}")
        if not principal_existed:
            raise KeyError(f"cannot remove unknown principal: {user_id!r}")
        await remove_conversions_of(user_id, guard.connection)
        if person is not None:
            await person_limits_store().remove(person, conn=guard.connection)
        opened = await record_principal_end(guard, listed)
    try:
        await policy_version.bump_policy_version()
    except Exception as exc:
        raise EnforcementNotRefreshedError(user_id, "removed", exc) from exc
    try:
        await revoke_owned_keys(user_id)
    except Exception as exc:
        raise OwnedKeysNotRevokedError(user_id, exc) from exc
    if opened is not None:
        await complete_end(opened.row, opened.holder)


class SkeletonAccountsAdminServices:
    """The application's implementation of the ``AccountsAdminServices`` Protocol.

    Injected onto ``settings.admin`` at ``AuthAdapter`` construction so every
    accounts-provider factory reaches it as ``settings.admin`` (never by importing this
    module). Every method mutates application-owned policy state and bumps the policy
    version so enforcement follows immediately; the role, disable and remove methods hold
    the last-admin guard.
    """

    async def create_principal(
        self,
        user_id: str,
        *,
        kind: AddedPrincipalKind,
        display_name: str,
        created_by: str | None,
        role: str,
    ) -> None:
        """Create the principal row and apply its role; see :func:`create_principal`."""
        await create_principal(user_id, kind=kind, display_name=display_name, created_by=created_by, role=role)

    async def apply_role(self, user_id: str, role: str) -> None:
        """Assign role ``role`` to ``user_id``'s enforced policy.

        See :func:`~tai42_skeleton.access_control.roles.apply_role`.
        """
        await roles.apply_role(user_id, role, change=f"given the role {role}")

    async def remove_policy(self, user_id: str, owned: OwnedChoice | None) -> None:
        """Delete a principal's policy AND principal row and revoke every key it owned; see :func:`delete_principal`."""
        await delete_principal(user_id, owned)

    async def refuse_removals(self, user_ids: Collection[str], owned: OwnedChoice | None) -> None:
        """Raise what refuses the removal of ``user_ids`` together, nothing written; see :func:`refuse_removals`."""
        await refuse_removals(user_ids, owned)

    async def set_user_disabled(
        self, user_id: str, disabled: bool, *, credential_write: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Set/clear the disabled marker on ``user_id``'s principal; see :func:`set_principal_disabled`."""
        await set_principal_disabled(user_id, disabled, credential_write=credential_write)

    async def principal_roles(self, user_ids: Sequence[str]) -> Mapping[str, str | None]:
        """The role each principal holds; see :func:`~tai42_skeleton.access_control.roles.principal_roles`."""
        return await roles.principal_roles(user_ids)

    async def role_exists(self, role: str) -> bool:
        """Whether ``role`` names a role; see :func:`~tai42_skeleton.access_control.roles.role_exists`."""
        return await roles.role_exists(role)

    def acting_principal(self) -> str | None:
        """The principal acting now; see :func:`~tai42_contract.access_control.acting_principal`."""
        return acting_principal()

    async def remove_person_limits(self, person: str) -> None:
        """Delete ``person``'s per-person settings override; a person with none: nothing done."""
        await person_limits_store().remove(person)
