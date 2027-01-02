"""A role taking effect: its assignment to a principal, and a role's write or restore reaching its holders.

An assignment copies the role's scopes and condition into the principal's enforced policy and
sets its role pointer, under the principal guard. A role written or restored moves the policy
version once it has committed, so every holder's next request reads it. The stored files a
role's condition names are held through an assignment, a restore and a rollback; no other write
brings in a condition that names one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning import VersionedStoreTransaction
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.access_control import management, policy_version
from tai42_skeleton.access_control.owed_completions import EnforcementNotRefreshedError, PolicyHistoryNotWrittenError
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.policy_store import ac_policy_store
from tai42_skeleton.access_control.roles import _KIND, StoredRole, role_store
from tai42_skeleton.access_control.store import access_control_store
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
    from tai42_skeleton.versioning.store import versioned_store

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
