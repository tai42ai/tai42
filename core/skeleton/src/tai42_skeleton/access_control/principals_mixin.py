"""The access-control store's principals: their rows' create, read, update and delete, and the last-admin guard.

:class:`PrincipalsStoreMixin` is mixed into
:class:`~tai42_skeleton.access_control.store.PostgresAccessControlStore`, so
``access_control_store()`` exposes the policy and principal surfaces as ONE store — the
``disabled`` writer, and a principal's create with its first policy, touch both tables in one
transaction through the policy half's cursor-level writers.

The mixin's reads and unguarded writes reach Postgres through the host store's
:meth:`PrincipalsStoreMixin._pool`; every taker of the principal guard's key, shared or
exclusive — the ``disabled`` writer, a principal's create with its first policy, the guarded
mutations — through its :meth:`PrincipalsStoreMixin._guard_pool`, a pool of the guard's own role,
which the host store's key policy edit leases too. The store resolves both through its own
module (``client_ctx``, ``dedicated_pool``) at call time. Policy rows are read and written through
:mod:`tai42_skeleton.access_control.policy_rows`, which the store uses too, so this module
never imports the store it is mixed into.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from tai42_contract.access_control import DISABLED_CLAIM
from tai42_contract.access_control.models import AccessPolicy, PrincipalKind
from tai42_contract.accounts.errors import LastAdminError
from tai42_kit.clients.impl.postgres import Json, read_connection

from tai42_skeleton.access_control.policy_rows import (
    policy_body_from_row,
    refuse_empty_policy_edit,
    resolve_policy_restore,
    resolve_policy_update,
    write_policy_body,
)
from tai42_skeleton.access_control.user import (
    DEPLOYMENT_CREATED_BY,
    DEPLOYMENT_KIND,
    DEPLOYMENT_PRINCIPAL,
    DeploymentPrincipalAdminError,
    is_admin_policy,
    refuse_reserved_principal_identity,
)
from tai42_skeleton.db.lock_keys import FIRST_PRINCIPAL_LOCK_KEY

# The refusal every guarded door raises when a change would leave no enabled admin principal.
LAST_ADMIN_MESSAGE = "the last enabled admin principal cannot be demoted, disabled or deleted"

# The principal row shape every principal read/insert returns, in one place.
_PRINCIPAL_COLUMNS = "user_id, kind, display_name, created_by, disabled, created_at"

# Whether the deployment is initialised: a principal other than the deployment's own exists. Its one parameter is
# ``DEPLOYMENT_KIND``.
_ADDED_PRINCIPAL_EXISTS_SQL = "SELECT 1 FROM access_control_principals WHERE kind <> %s LIMIT 1"


def _holds_admin_standing(body: dict[str, Any]) -> bool:
    """Whether a principal's OWN policy ``body`` lets it act as an admin.

    Admin-shaped (:func:`~tai42_skeleton.access_control.user.is_admin_policy` on the own row,
    no owner, so ``owner_policy`` is ``None``) AND not carrying the ``disabled`` marker that
    enforcement denies on (:func:`~tai42_skeleton.access_control.standing.resolve_standing`).
    The marker is the principal row's ``disabled`` column projected by
    :func:`_apply_disabled_on_cursor`, so the two always agree.
    """
    if body["policy_data"].get(DISABLED_CLAIM) is True:
        return False
    return is_admin_policy(AccessPolicy(**body), None)


def _principal_row(row: tuple[Any, ...]) -> dict[str, Any]:
    """Assemble a principal dict from a ``_PRINCIPAL_COLUMNS`` row."""
    user_id, kind, display_name, created_by, disabled, created_at = row
    return {
        "user_id": user_id,
        "kind": kind,
        "display_name": display_name,
        "created_by": created_by,
        "disabled": disabled,
        "created_at": created_at,
    }


async def _enabled_admins_on_cursor(cur: Any, excluding: str | None) -> list[tuple[str, PrincipalKind]]:
    """Each enabled admin principal's id and kind, ``excluding`` left out, read on ``cur``.

    An admin is a principal whose row is not ``disabled`` and whose OWN policy row holds admin
    standing (:func:`_holds_admin_standing`: ``"*"`` scopes, no condition, no ``disabled``
    marker). Reusing the shared admin predicate and the marker enforcement reads keeps this
    list from drifting from the principals enforcement lets act as admin.
    """
    await cur.execute(
        "SELECT pr.user_id, pr.kind, p.scopes, p.policy_data, p.condition "
        "FROM access_control_principals pr "
        "JOIN access_control_policies p ON p.user_id = pr.user_id "
        "WHERE pr.disabled = FALSE AND pr.user_id IS DISTINCT FROM %s "
        "ORDER BY pr.user_id",
        (excluding,),
    )
    rows = await cur.fetchall()
    return [
        (row[0], cast("PrincipalKind", row[1])) for row in rows if _holds_admin_standing(policy_body_from_row(row[2:]))
    ]


async def _count_other_enabled_admins_on_cursor(cur: Any, user_id: str) -> int:
    """Enabled admin principals OTHER than ``user_id``, counted on ``cur``."""
    return len(await _enabled_admins_on_cursor(cur, user_id))


async def _target_is_enabled_admin_on_cursor(cur: Any, user_id: str) -> bool:
    """Whether ``user_id``'s OWN policy row holds admin standing, read on ``cur``.

    The same :func:`_holds_admin_standing` predicate the count applies, on the target's own
    row. ``False`` when the target has no policy row. The caller pairs this with the
    target's ``disabled`` column to decide whether changing it could strand the deployment
    with no enabled admin.
    """
    await cur.execute(
        "SELECT scopes, policy_data, condition FROM access_control_policies WHERE user_id = %s",
        (user_id,),
    )
    row = await cur.fetchone()
    if row is None:
        return False
    return _holds_admin_standing(policy_body_from_row(row))


async def _apply_disabled_on_cursor(cur: Any, user_id: str, disabled: bool) -> dict[str, Any]:
    """Write the ``disabled`` marker to BOTH homes on ``cur`` and return the committed body.

    The single spelling of the ``disabled`` flip: it updates the AUTHORITATIVE
    ``access_control_principals.disabled`` column AND the enforcement projection
    ``access_control_policies.policy_data->'disabled'`` on the principal's own policy row, so
    the two can never drift: every other policy write carries the stored marker forward
    (``store._carry_server_owned_claims``) and the key mint refuses a supplied one
    (``store.refuse_disabled_claim_at_mint``). Raises ``KeyError`` when the principal row or
    its policy row is absent (an invariant breach, never a silent no-op).
    """
    await cur.execute(
        "UPDATE access_control_principals SET disabled = %s WHERE user_id = %s",
        (disabled, user_id),
    )
    if cur.rowcount == 0:
        raise KeyError(f"cannot set disabled marker for unknown principal: {user_id!r}")
    await cur.execute(
        "SELECT scopes, policy_data, condition FROM access_control_policies WHERE user_id = %s FOR UPDATE",
        (user_id,),
    )
    row = await cur.fetchone()
    if row is None:
        raise KeyError(f"principal {user_id!r} has no policy row to project 'disabled' onto")
    body = policy_body_from_row(row)
    policy_data = dict(body["policy_data"])
    if disabled:
        policy_data[DISABLED_CLAIM] = True
    else:
        policy_data.pop(DISABLED_CLAIM, None)
    body["policy_data"] = policy_data
    await write_policy_body(cur, user_id, body)
    return body


async def _insert_principal_on_cursor(
    cur: Any, user_id: str, kind: str, display_name: str, created_by: str | None
) -> dict[str, Any]:
    """Insert a principal row on ``cur`` and return it; a duplicate ``user_id`` raises ``ValueError``.

    A reserved identity is refused before the insert. The ``PRIMARY KEY (user_id)`` rejects a
    racing duplicate as the authority, never a silent second row.
    """
    refuse_reserved_principal_identity(user_id, kind)
    try:
        await cur.execute(
            f"INSERT INTO access_control_principals (user_id, kind, display_name, created_by) "  # noqa: S608 constant column list, not user input
            f"VALUES (%s, %s, %s, %s) RETURNING {_PRINCIPAL_COLUMNS}",
            (user_id, kind, display_name, created_by),
        )
    except UniqueViolation as exc:
        raise ValueError(f"principal already exists: {user_id!r}") from exc
    row = await cur.fetchone()
    assert row is not None  # noqa: S101 — INSERT ... RETURNING always yields the inserted row
    return _principal_row(row)


async def _principal_rows_on(conn: AsyncConnection[TupleRow], user_ids: Collection[str]) -> dict[str, dict[str, Any]]:
    """The rows of ``user_ids`` by id, read on ``conn``; an id with no row is absent, and no id reads nothing."""
    if not user_ids:
        return {}
    async with conn.cursor() as cur:
        await cur.execute(
            f"SELECT {_PRINCIPAL_COLUMNS} FROM access_control_principals WHERE user_id = ANY(%s)",  # noqa: S608 constant column list, not user input
            (sorted(set(user_ids)),),
        )
        rows = await cur.fetchall()
    return {row[0]: _principal_row(row) for row in rows}


@dataclass(frozen=True, slots=True)
class SharedPrincipalGuard:
    """A share of the principal guard's lock: its transaction's connection and the principal rows read under it.

    Every read made through it is made under the share, so no guarded mutation lands between it
    and a write the share's holder makes on the connection.
    """

    connection: AsyncConnection[TupleRow]
    principals: dict[str, dict[str, Any]]

    async def read_principals(self, user_ids: Collection[str]) -> dict[str, dict[str, Any]]:
        """The rows of ``user_ids`` by id as they stand under the share; an id with no row is absent."""
        return await _principal_rows_on(self.connection, user_ids)

    async def enabled_admins(self) -> list[tuple[str, PrincipalKind]]:
        """Each enabled admin principal's id and kind as they stand under the share, in id order."""
        async with self.connection.cursor() as cur:
            return await _enabled_admins_on_cursor(cur, None)


class PrincipalGuard:
    """The last-admin rule and the mutations it gates, bound to one advisory-locked cursor.

    "Admin" is every principal with an enabled row whose own policy holds admin standing
    (:func:`_holds_admin_standing`: admin-shaped and free of the ``disabled`` marker
    enforcement denies on). The rule is
    :meth:`refuse_if_last_admin`; every door that can strand the admins — a disable, a
    delete, a role assignment, and a key/policy-door write to a principal's own row — runs it
    here, before its write. Every policy body written here passes :meth:`_write_own_policy`,
    which never makes the deployment's own principal an admin.

    Runs as a single serialized transaction under :data:`FIRST_PRINCIPAL_LOCK_KEY`.
    Every method runs on the guard's own cursor, so the last-admin count and the mutation it
    gates commit or roll back together — never a count in one transaction and the write in
    another. The identity-provider revocation a delete also needs touches Redis and cannot
    join this transaction; the caller runs it AFTER the guarded transaction commits (see
    :func:`~tai42_skeleton.access_control.principal_lifecycle.delete_principal`). Another store's
    write joins the transaction on :attr:`connection`.
    """

    def __init__(self, conn: AsyncConnection[TupleRow], cur: Any, store: Any) -> None:
        """Bind the guard to ``conn``'s advisory-locked cursor ``cur`` and the ``store`` that opened it."""
        self.connection = conn
        self._cur = cur
        self._store = store

    async def create_principal(
        self, user_id: str, kind: str, display_name: str, created_by: str | None
    ) -> dict[str, Any]:
        """Insert the principal row under the guard and return it.

        A duplicate ``user_id`` raises ``ValueError``; the deployment's own id under another kind, its
        kind under another id and an id in the platform's reserved ``system:`` namespace are refused
        before the insert.
        """
        return await _insert_principal_on_cursor(self._cur, user_id, kind, display_name, created_by)

    async def create_deployment_principal(self) -> dict[str, Any]:
        """Insert the deployment's own principal row under the guard and return it; a second raises ``ValueError``."""
        return await _insert_principal_on_cursor(
            self._cur, DEPLOYMENT_PRINCIPAL, DEPLOYMENT_KIND, DEPLOYMENT_PRINCIPAL, DEPLOYMENT_CREATED_BY
        )

    async def read(self, user_id: str) -> dict[str, Any] | None:
        """The target principal row locked ``FOR UPDATE`` under the guard, or ``None`` when absent.

        The authoritative row the refusal and mutation decide on, never a pre-lock snapshot.
        """
        await self._cur.execute(
            f"SELECT {_PRINCIPAL_COLUMNS} FROM access_control_principals WHERE user_id = %s FOR UPDATE",  # noqa: S608 constant column list, not user input
            (user_id,),
        )
        row = await self._cur.fetchone()
        return _principal_row(row) if row is not None else None

    async def target_is_enabled_admin(self, user_id: str) -> bool:
        """Whether the target's own policy row holds admin standing, read under the lock."""
        return await _target_is_enabled_admin_on_cursor(self._cur, user_id)

    async def count_other_enabled_admins(self, user_id: str) -> int:
        """Enabled admin principals OTHER than the target, counted under the lock."""
        return await _count_other_enabled_admins_on_cursor(self._cur, user_id)

    async def refuse_if_last_admin(self, user_id: str, resulting_body: dict[str, Any] | None = None) -> None:
        """Raise :class:`~tai42_contract.accounts.errors.LastAdminError` when the change leaves no enabled admin.

        ``resulting_body`` is the target's own policy after the change, or ``None`` when the
        change removes the target from the count (a disable or a delete). The change is judged
        by the standing it leaves, not only the shape: the resulting body carries the target's
        stored ``disabled`` marker, so a disabled target never holds standing. Call it
        BEFORE the write: the target's current standing is read on this cursor. Nothing to
        refuse when the result still holds admin standing, when the target has no principal
        row or its row is disabled, or when its current policy does not hold admin standing;
        otherwise the OTHER enabled admins are counted, and zero refuses.
        """
        if resulting_body is not None and _holds_admin_standing(resulting_body):
            return
        principal = await self.read(user_id)
        if principal is None or principal["disabled"]:
            return
        if await self.target_is_enabled_admin(user_id) and await self.count_other_enabled_admins(user_id) == 0:
            raise LastAdminError(LAST_ADMIN_MESSAGE)

    async def policy_body(self, user_id: str) -> dict[str, Any] | None:
        """The target's policy body locked ``FOR UPDATE`` under the guard, or ``None`` when it has none."""
        await self._cur.execute(
            "SELECT scopes, policy_data, condition FROM access_control_policies WHERE user_id = %s FOR UPDATE",
            (user_id,),
        )
        row = await self._cur.fetchone()
        return policy_body_from_row(row) if row is not None else None

    async def write_policy(self, user_id: str, body: dict[str, Any]) -> None:
        """Write ``body`` as the target's policy under the guard, creating the row when absent.

        Concrete scopes are validated against live routes with their route rows locked
        ``FOR SHARE`` (a ``ValueError`` names an unbacked scope).
        """
        if body["scopes"]:
            await self._store._lock_and_validate_scopes(self._cur, body["scopes"])
        await self._write_own_policy(user_id, body)
        if self._cur.rowcount == 0:
            await self._cur.execute(
                "INSERT INTO access_control_policies (user_id, scopes, policy_data, condition) VALUES (%s, %s, %s, %s)",
                (user_id, body["scopes"], Json(body["policy_data"]), Json(body["condition"])),
            )

    async def update_policy_fields(self, user_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        """A partial policy edit under the guard, refused when it demotes the last enabled admin.

        The last-admin refusal runs first, then the refusal of a policy left with neither a
        scope nor a condition, worded for a principal. Returns the committed body, or ``None``
        when the target has no policy row.
        """
        body = await resolve_policy_update(self._store, self._cur, user_id, updates)
        if body is None:
            return None
        await self.refuse_if_last_admin(user_id, body)
        refuse_empty_policy_edit(updates, body, principal=True)
        await self._write_own_policy(user_id, body)
        return body

    async def restore_policy_body(self, user_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        """A rollback write under the guard, refused when it demotes the last enabled admin.

        Returns the restored body, or ``None`` when the target has no policy row.
        """
        resolved = await resolve_policy_restore(self._cur, user_id, body)
        if resolved is None:
            return None
        await self.refuse_if_last_admin(user_id, resolved)
        await self._write_own_policy(user_id, resolved)
        return resolved

    async def _write_own_policy(self, user_id: str, body: dict[str, Any]) -> None:
        """Write ``body`` over the target's policy row on the guard's cursor.

        Raises :class:`~tai42_skeleton.access_control.user.DeploymentPrincipalAdminError`, nothing
        written, where the target is the deployment's own principal and ``body`` is admin-shaped:
        it never counts in the last-admin rule.
        """
        if user_id == DEPLOYMENT_PRINCIPAL and is_admin_policy(AccessPolicy(**body), None):
            raise DeploymentPrincipalAdminError
        await write_policy_body(self._cur, user_id, body)

    async def set_disabled(self, user_id: str, disabled: bool) -> dict[str, Any]:
        """Flip the target's ``disabled`` marker on both homes under the lock; return the committed body."""
        return await _apply_disabled_on_cursor(self._cur, user_id, disabled)

    async def delete(self, user_id: str) -> tuple[bool, bool]:
        """Delete the target's policy row and principal row under the lock.

        Returns ``(policy_existed, principal_existed)`` so the caller can surface an
        invariant breach (a principal with no policy row, or a row that vanished) loudly.
        """
        await self._cur.execute("DELETE FROM access_control_policies WHERE user_id = %s", (user_id,))
        policy_existed = self._cur.rowcount > 0
        await self._cur.execute("DELETE FROM access_control_principals WHERE user_id = %s", (user_id,))
        principal_existed = self._cur.rowcount > 0
        return policy_existed, principal_existed


class PrincipalsStoreMixin(ABC):
    """The principal CRUD methods of the access-control store."""

    @abstractmethod
    def _pool(self) -> AbstractAsyncContextManager[AsyncConnectionPool[AsyncConnection[TupleRow]]]:
        """The host store's app-pooled Postgres client, as an async context manager yielding its pool."""

    @abstractmethod
    async def _guard_pool(self) -> AsyncConnectionPool[AsyncConnection[TupleRow]]:
        """The pool every taker of the principal guard's key leases, shared or exclusive, and every key policy edit.

        The work a holder runs meanwhile leases the skeleton pool, never this one.
        """

    async def create_first_principal(self, user_id: str, kind: str, display_name: str) -> dict[str, Any] | None:
        """Insert the FIRST added principal (the setup door's owner) under an advisory lock, or ``None``.

        One transaction: take ``pg_advisory_xact_lock`` on :data:`FIRST_PRINCIPAL_LOCK_KEY`, and
        insert only when no added principal exists; the deployment's own does not count. Returns
        the inserted row, or ``None`` when an added principal already exists — the setup door's 409
        signal. The owner has no creator, so ``created_by`` is ``NULL``. A reserved identity is
        refused as :meth:`PrincipalGuard.create_principal` refuses it.
        """
        pool = await self._guard_pool()
        async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (FIRST_PRINCIPAL_LOCK_KEY,))
            await cur.execute(_ADDED_PRINCIPAL_EXISTS_SQL, (DEPLOYMENT_KIND,))
            if await cur.fetchone() is not None:
                return None
            return await _insert_principal_on_cursor(cur, user_id, kind, display_name, None)

    @asynccontextmanager
    async def principal_guard_txn(self) -> AsyncIterator[PrincipalGuard]:
        """One transaction under :data:`FIRST_PRINCIPAL_LOCK_KEY` for a last-admin-guarded mutation.

        The mutation is a disable, a delete, a role assignment or a policy write to a
        principal's own row. A concurrent guarded change blocks at the lock and re-evaluates
        the admin count against committed state, so two changes that each remove one of the
        last two enabled admins can never both pass. On the yielded guard the caller re-reads,
        counts, and mutates on this one cursor; the re-read, the last-admin refusal, and the
        write all commit or roll back together on block exit — a refusal leaves nothing
        written. Its connection is the guard pool's, so a taker waiting for the key holds no
        connection of the skeleton pool, which the holder's body and every share's body lease.
        """
        pool = await self._guard_pool()
        async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (FIRST_PRINCIPAL_LOCK_KEY,))
            yield PrincipalGuard(conn, cur, self)

    @asynccontextmanager
    async def shared_guard_txn(self, user_ids: Collection[str]) -> AsyncIterator[SharedPrincipalGuard]:
        """One guard pool transaction under a SHARE of :data:`FIRST_PRINCIPAL_LOCK_KEY`, with the rows of ``user_ids``.

        An id with no row is absent from the rows. Shares never wait for each other; every guarded
        mutation takes the key exclusively (:meth:`principal_guard_txn`) — one lock space, one pool
        for its takers — so it waits for a share held through the block, and a share taken after
        it waits for its commit and reads the rows it left. Released at the transaction's end, the
        block's exit; a body's leases of the skeleton pool never wait on a taker. A write on the
        yielded connection commits or rolls back with the block.
        """
        pool = await self._guard_pool()
        async with pool.connection() as conn, conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute("SELECT pg_advisory_xact_lock_shared(%s)", (FIRST_PRINCIPAL_LOCK_KEY,))
            yield SharedPrincipalGuard(connection=conn, principals=await _principal_rows_on(conn, user_ids))

    async def principal_policies(self, user_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Each existing principal's own policy body, by principal id, in one query.

        A principal with no policy row maps to the empty body; an id with no principal row
        is absent.
        """
        if not user_ids:
            return {}
        async with (
            self._pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT pr.user_id, p.scopes, p.policy_data, p.condition FROM access_control_principals pr "
                "LEFT JOIN access_control_policies p ON p.user_id = pr.user_id WHERE pr.user_id = ANY(%s)",
                (list(user_ids),),
            )
            rows = await cur.fetchall()
        return {row[0]: policy_body_from_row(row[1:]) for row in rows}

    async def get_principal(self, user_id: str) -> dict[str, Any] | None:
        """The principal row for ``user_id``, or ``None`` when none exists."""
        async with (
            self._pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT user_id, kind, display_name, created_by, disabled, created_at "
                "FROM access_control_principals WHERE user_id = %s",
                (user_id,),
            )
            row = await cur.fetchone()
        return _principal_row(row) if row is not None else None

    async def list_principals(self) -> list[dict[str, Any]]:
        """Every principal row, ordered by ``created_at`` then ``user_id``."""
        async with (
            self._pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT user_id, kind, display_name, created_by, disabled, created_at "
                "FROM access_control_principals ORDER BY created_at, user_id"
            )
            rows = await cur.fetchall()
        return [_principal_row(row) for row in rows]

    async def any_added_principal_exists(self) -> bool:
        """Whether the deployment is initialised — the ``needs_setup`` / setup-door 409 predicate.

        It is once a principal other than the deployment's own exists.
        """
        async with (
            self._pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(_ADDED_PRINCIPAL_EXISTS_SQL, (DEPLOYMENT_KIND,))
            return await cur.fetchone() is not None

    async def update_principal_display_name(self, user_id: str, display_name: str) -> dict[str, Any] | None:
        """Update a principal's display name and return the row, or ``None`` when it is absent."""
        async with (
            self._pool() as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "UPDATE access_control_principals SET display_name = %s WHERE user_id = %s "
                "RETURNING user_id, kind, display_name, created_by, disabled, created_at",
                (display_name, user_id),
            )
            row = await cur.fetchone()
        return _principal_row(row) if row is not None else None

    async def delete_principal(self, user_id: str) -> bool:
        """Delete a principal row. Returns whether a row existed.

        The single-row delete of the setup rollback, which removes the owner's policy row
        itself. The last-admin-guarded delete of BOTH the principal and its policy row is
        :meth:`PrincipalGuard.delete`.
        """
        async with (
            self._pool() as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("DELETE FROM access_control_principals WHERE user_id = %s", (user_id,))
            return cur.rowcount > 0
