"""Postgres-backed access-control POLICY store.

The enforced authorization rules: per-user policy bodies and the route/scope +
dynamic-pattern mappings the auth gate reads and the management surface writes.
Postgres is the SOLE store for these rules; there is no second backend and no
selection knob.

Scope of this store — POLICY RULES ONLY. Two live counter surfaces stay in Redis
and never touch this store: the plain-Redis ``ac:policy_version`` cache-buster and
the plain-Redis ``ac:context:*`` per-user live-counter hashes (deleted by the
revoke orchestration in ``management``; created by the first counter write). The
api-key IDENTITY record (key hash -> ``{user_id, owner_user_id, description}``) is owned by the
identity provider's own storage, reached only through the ``ApiKeyIdentityProvider``
API — never here.

Mirrors :class:`~tai42_skeleton.versioning.store.PostgresVersionedStore`: Postgres is
reached through the app-pooled ``PostgresClient`` via ``client_ctx`` so it shares
one pool per DSN, and every multi-row mutation runs inside one ``conn.transaction()``
(real ACID), so consistency rides ordinary transactional SQL with no optimistic-lock
retry loop. Identities are column VALUES (parameterized,
injection-safe), so there is no identifier charset guard: an OIDC subject
containing ``:``/``@``/unicode is a plain bound value. Scope membership is DERIVED
(``WHERE scope_id = %s``), with no reverse index to keep consistent, so a scope-strip
cascade is one ``UPDATE ... array_remove`` and can never corrupt an index.

A change of the route table that takes a scope's last url strips the scope from every
policy in the same transaction, whichever write it is: a url mapped to another scope, pinned
public or unmapped, or the scope removed. A map, a pin and an unmap first take the one lock over
the route table's writers, so of two that together take a scope's last urls the second sees what
the first committed. The interleave with a grant of that scope is closed
by ROW-LOCK COUPLING: a grant locks the granted scopes' route rows ``FOR SHARE`` while it
validates and writes the policy, and a route write takes its rows' exclusive lock BEFORE it
strips policies. The two lock modes conflict, so the operations serialize — a grant
either commits before the route write (which then strips the freshly-granted scope) or
runs after it and fails validation because the scope has no live route.

The version-aware caches stay in the verifier/enforcer on top of the
RAW reads this store exposes; the store does no caching of its own.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM, UNIVERSAL_SCOPE
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_skeleton.access_control.path_canon import canonicalize_path, under_prefix
from tai42_skeleton.access_control.policy_rows import (
    POLICY_COLUMNS,
    policy_body_from_row,
    refuse_empty_policy_edit,
    resolve_policy_restore,
    resolve_policy_update,
    write_policy_body,
)
from tai42_skeleton.access_control.principals_mixin import PrincipalsStoreMixin
from tai42_skeleton.access_control.settings import AccessControlSettings, access_control_settings
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.dedicated_pools import dedicated_pool

#: The role of the skeleton database's dedicated pool every taker of the principal guard's key leases.
PRINCIPAL_GUARD_ROLE: Final = "principal-guard"

#: The claims that say a policy row is a key's and whose key it is.
_KEY_CLAIMS: Final = (KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM)


def _canonical_url(url: str) -> str:
    """The one canonical form of a route url — the form ``resolve_resource_ids`` looks every request up in.

    Each segment decoded once, slashes collapsed, dot segments resolved, no trailing slash
    (:func:`~tai42_skeleton.access_control.path_canon.canonicalize_path`), so a stored row can
    never be a spelling no request reaches. A url with no canonical form raises
    ``MalformedPathError`` (a ``ValueError``).
    """
    return canonicalize_path(url)


@dataclass(frozen=True, slots=True)
class KeepPattern:
    """A writer's word that a url keeps the pattern its row holds; a url with no row gets none."""


KEEP_PATTERN: Final = KeepPattern()


class RouteRow(NamedTuple):
    """One row of the route table: a canonical url, the scope id or public marker it holds, its pattern.

    A row to write may carry ``KEEP_PATTERN`` in place of its pattern.
    """

    url: str
    scope_id: str
    pattern: str | KeepPattern | None


@dataclass(frozen=True, slots=True)
class RouteChange:
    """What a change of the route table did beside its rows.

    ``emptied_scopes`` are the scopes it took a url from and left with none, by name, whether or not
    a policy listed them. ``rewritten`` is the committed body of each policy they were stripped from,
    by user id.
    """

    emptied_scopes: tuple[str, ...] = ()
    rewritten: dict[str, dict[str, Any]] = field(default_factory=dict)


def scope_route(scope_id: str, url: str, pattern: str | KeepPattern | None = None) -> RouteRow:
    """The row mapping ``url`` to ``scope_id``, the url in its canonical form and the ``pattern`` verbatim.

    The universal grant ``"*"`` is not a route scope: removing such a route's last url would cascade
    ``"*"`` out of every admin's grant, so it raises ``ValueError``.
    """
    if scope_id == UNIVERSAL_SCOPE:
        raise ValueError(f"{scope_id!r} is the universal grant, not a route scope")
    return RouteRow(_canonical_url(url), scope_id, pattern)


def public_route(url: str, pattern: str | KeepPattern | None = None) -> RouteRow:
    """The row pinning ``url`` public, the url in its canonical form and the ``pattern`` verbatim.

    Raises ``ValueError`` when ``url`` falls under a reserved management prefix
    (``reserved_public_pin_prefixes``): the access-control control plane must not be
    pinnable public. The verifier also drops the public marker for a reserved-prefix path at
    resolution, so the invariant holds even against a pattern or a direct write that
    is not made of this row — this loud reject is the operator-facing half.
    """
    settings = access_control_settings()
    url = _canonical_url(url)
    for prefix in settings.reserved_public_pin_prefixes:
        if under_prefix(url, prefix):
            raise ValueError(
                f"{url!r} is under the reserved access-control management prefix {prefix!r} and cannot be pinned public"
            )
    return RouteRow(url, settings.public_resource_id, pattern)


class PostgresAccessControlStore(PrincipalsStoreMixin):
    """Postgres implementation of the access-control policy store (policies, routes, principals)."""

    def _settings(self) -> AccessControlSettings:
        return access_control_settings()

    def _pool(self) -> AbstractAsyncContextManager[AsyncConnectionPool[AsyncConnection[TupleRow]]]:
        """The app-pooled Postgres client for the skeleton component, through this module's ``client_ctx``."""
        return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))

    async def _guard_pool(self) -> AsyncConnectionPool[AsyncConnection[TupleRow]]:
        """The skeleton database's principal-guard pool, through this module's ``dedicated_pool``."""
        return await dedicated_pool(PRINCIPAL_GUARD_ROLE)

    # -- route / scope enumeration -------------------------------------------

    async def get_all_existing_scopes(self) -> dict[str, str]:
        """Every NON-public route mapping as ``{url: scope_id}``, by url.

        The public marker names no scope, so a public route is excluded.
        """
        public = self._settings().public_resource_id
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT url, scope_id FROM access_control_routes WHERE scope_id <> %s ORDER BY url",
                (public,),
            )
            rows = await cur.fetchall()
        return dict(rows)

    async def get_all_route_mappings(self) -> dict[str, str]:
        """Every route mapping as ``{url: scope_id}``, including public routes marked with the public marker.

        ``get_all_existing_scopes`` filters those out; this is the full faithful set a backup needs so an explicit
        public mapping round-trips instead of silently reverting to protected on restore.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT url, scope_id FROM access_control_routes ORDER BY url")
            rows = await cur.fetchall()
        return dict(rows)

    async def get_all_existing_patterns(self) -> dict[str, str]:
        """Every dynamic route's ``{url: pattern}`` mapping.

        The regex an operator registered for a url so the verifier matches request paths onto that url's scope.
        Empty when no url carries a dynamic pattern.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT url, pattern FROM access_control_routes WHERE pattern IS NOT NULL ORDER BY url")
            rows = await cur.fetchall()
        return dict(rows)

    # -- runtime reads (backing the verifier's version-keyed caches) ---------

    async def fetch_route(self, path: str) -> str | None:
        """The scope id a request ``path`` maps to (exact route), or ``None`` when the path has no mapping.

        A legitimately-unknown route is denied downstream.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT scope_id FROM access_control_routes WHERE url = %s", (path,))
            row = await cur.fetchone()
        return row[0] if row is not None else None

    async def fetch_dynamic_patterns(self) -> list[tuple[str, str]]:
        """Every dynamic route row as a ``(regex, url_template)`` pair, ordered by url.

        Two rows may carry one regex; each is its own pair. The verifier compiles each regex and, on a
        full match, resolves the url template's route. Empty when no dynamic pattern is registered.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT pattern, url FROM access_control_routes WHERE pattern IS NOT NULL ORDER BY url")
            rows = await cur.fetchall()
        return [(pattern, url) for pattern, url in rows]

    # -- route / scope mutations ---------------------------------------------

    async def place_routes(self, routes: Sequence[RouteRow]) -> RouteChange:
        """Write ``routes``, each url once, as one change of the route table, committed whole or not at all.

        Any prior binding of a url — its scope AND its pattern — is replaced, so a re-point, a
        pattern change and a pattern drop all leave exactly the row given. A ``KEEP_PATTERN`` is the
        pattern the url holds under the lock, none where it has no row. A scope the whole change
        leaves with no url is stripped from every policy that lists it.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            held = await self._lock_routes(cur, [route.url for route in routes])
            stored = {row.url: row.pattern for row in held}
            await cur.execute(
                "INSERT INTO access_control_routes (url, scope_id, pattern) "
                "SELECT * FROM unnest(%s::text[], %s::text[], %s::text[]) "
                "ON CONFLICT (url) DO UPDATE SET scope_id = EXCLUDED.scope_id, pattern = EXCLUDED.pattern",
                (
                    [route.url for route in routes],
                    [route.scope_id for route in routes],
                    [stored.get(route.url) if route.pattern is KEEP_PATTERN else route.pattern for route in routes],
                ),
            )
            return await self._strip_emptied_scopes(cur, {row.scope_id for row in held})

    async def remove_url_from_scope(self, url: str) -> RouteChange | None:
        """Unmap ``url``; ``None``, with nothing written, where it is not mapped.

        Where that was its scope's last url, the scope is stripped from every policy that lists it,
        in the same transaction. A url mapped to the public marker owns no scope, so its removal
        strips nothing.
        """
        url = _canonical_url(url)
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            held = await self._lock_routes(cur, [url])
            if not held:
                return None
            await cur.execute("DELETE FROM access_control_routes WHERE url = %s", (url,))
            return await self._strip_emptied_scopes(cur, {row.scope_id for row in held})

    async def _lock_routes(self, cur: Any, urls: list[str]) -> list[RouteRow]:
        """Lock the route table against every other writer and return the rows of ``urls`` as they stand under it.

        The mode conflicts with itself and with any insert, update or delete of a route, and with no
        read, a grant's ``FOR SHARE`` among them. It is a statement of its own: each later one reads
        what every earlier writer committed. A writer that took a row lock before it would deadlock
        with the holder's write of that row.
        """
        await cur.execute("LOCK TABLE access_control_routes IN SHARE ROW EXCLUSIVE MODE")
        await cur.execute("SELECT url, scope_id, pattern FROM access_control_routes WHERE url = ANY(%s)", (urls,))
        return [RouteRow(*row) for row in await cur.fetchall()]

    async def _strip_emptied_scopes(self, cur: Any, left: set[str]) -> RouteChange:
        """Strip from every policy each of the scopes ``left`` that no route maps to any more."""
        scopes = sorted(left - {self._settings().public_resource_id})
        if not scopes:
            return RouteChange()
        await cur.execute(
            "SELECT DISTINCT scope_id FROM access_control_routes WHERE scope_id = ANY(%s)",
            (scopes,),
        )
        backed = {row[0] for row in await cur.fetchall()}
        emptied = tuple(scope for scope in scopes if scope not in backed)
        rewritten: dict[str, dict[str, Any]] = {}
        for scope in emptied:
            rewritten |= await self._strip_scope_from_policies(cur, scope)
        return RouteChange(emptied_scopes=emptied, rewritten=rewritten)

    # -- public route pins ---------------------------------------------------

    async def get_public_route_pins(self) -> list[str]:
        """The sorted urls whose route value is the public marker.

        The same rows ``get_all_existing_scopes`` filters out. Empty when no route is pinned public.
        """
        public = self._settings().public_resource_id
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT url FROM access_control_routes WHERE scope_id = %s ORDER BY url",
                (public,),
            )
            rows = await cur.fetchall()
        return [row[0] for row in rows]

    async def unpin_public_route(self, url: str) -> bool:
        """Unpin ``url`` only when its value is EXACTLY the public marker.

        Deletes its route row and any dynamic pattern.
        Returns ``False`` — writing nothing — for an absent or scope-mapped url (those are not unpinnable through
        this path; the router 404s). Never touches scope rows. Committed in one transaction.

        The check and the delete are one statement, so a concurrent re-point of the same url
        cannot commit between them: the stricter "only when public" contract holds even under
        a racing writer.
        """
        url = _canonical_url(url)
        public = self._settings().public_resource_id
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("DELETE FROM access_control_routes WHERE url = %s AND scope_id = %s", (url, public))
            return cur.rowcount > 0

    async def remove_scope(self, scope_id: str) -> tuple[int, dict[str, dict[str, Any]]]:
        """Delete a scope: strip it from every token policy and delete every route that maps to it.

        Their dynamic patterns go with the deleted rows.

        Returns ``(deleted_count, {user_id: committed_body})`` — the count of
        route rows deleted PLUS token policies stripped (0 = the scope was truly
        absent, so the caller 404s; a scope with token references but no url mapping
        still strips those references, so the count is non-zero and the caller treats
        it as found), and, for each token the cascade rewrote, the exact committed
        body. The public marker names no scope, so removing it raises ``ValueError``. The
        universal grant ``"*"`` is not a route scope either: stripping it would take every
        admin and every role holder's grant at once, so removing it raises ``ValueError``
        with nothing written. All of it commits as one transaction.
        """
        public = self._settings().public_resource_id
        if scope_id == public:
            raise ValueError(f"{scope_id!r} is the public marker, not a removable scope")
        if scope_id == UNIVERSAL_SCOPE:
            raise ValueError(f"{scope_id!r} is the universal grant, not a removable scope")
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
        ):
            async with conn.transaction(), conn.cursor() as cur:
                # Delete the routes FIRST: the exclusive row lock this takes conflicts
                # with the ``FOR SHARE`` lock a concurrent grant of this scope holds, so
                # the delete waits for that grant to commit. Stripping AFTER the delete
                # therefore sees the freshly-granted scope and removes it too — the
                # grant cannot slip a stale scope past the cascade.
                await cur.execute("DELETE FROM access_control_routes WHERE scope_id = %s", (scope_id,))
                routes_deleted = cur.rowcount
                affected = await self._strip_scope_from_policies(cur, scope_id)
            return routes_deleted + len(affected), affected

    async def _strip_scope_from_policies(self, cur: Any, scope_id: str) -> dict[str, dict[str, Any]]:
        """Strip ``scope_id`` from every policy that lists it in one ``UPDATE ... array_remove ... RETURNING``.

        Returns ``{user_id: committed_body}`` — the exact rows the strip changed, each the caller
        records as a new version. Deriving the affected set from the UPDATE's own
        RETURNING (not a prior SELECT) keeps the recorded history in lockstep with the
        rows the strip actually committed, even under a concurrent grant.
        """
        await cur.execute(
            f"UPDATE access_control_policies SET scopes = array_remove(scopes, %s) "  # noqa: S608 query built from constant, code-defined identifiers, not user input
            f"WHERE %s = ANY(scopes) RETURNING user_id, {POLICY_COLUMNS}",
            (scope_id, scope_id),
        )
        rows = await cur.fetchall()
        return {user_id: policy_body_from_row(tuple(policy_cols)) for user_id, *policy_cols in rows}

    # -- policy reads / writes -----------------------------------------------

    async def get_policy_body(self, user_id: str) -> dict[str, Any] | None:
        """The full policy body enforcement serves for ``user_id``, or ``None`` when the user has no policy row.

        This is the canonical record the durable version history mirrors verbatim.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT {POLICY_COLUMNS} FROM access_control_policies WHERE user_id = %s",  # noqa: S608 query built from constant, code-defined identifiers, not user input
                (user_id,),
            )
            row = await cur.fetchone()
        return policy_body_from_row(row) if row is not None else None

    async def count_policies_with_role(self, role_name: str, pointer_key: str) -> int:
        """How many enforced policies currently point at role ``role_name``.

        The LIVE role pointer lives under ``policy_data[pointer_key]``. This is the fail-closed read seam the
        delete-of-assigned guard consults so a role still assigned to any principal can
        never be deleted. ``pointer_key`` is passed in by the caller (the single source of
        truth ``ROLE_POINTER_KEY``) rather than hardcoded here, so the JSON key can never
        drift from the pointer the assignment writes.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT COUNT(*) FROM access_control_policies WHERE policy_data ->> %s = %s",
                (pointer_key, role_name),
            )
            row = await cur.fetchone()
        return int(row[0]) if row is not None else 0

    async def list_minted_policies(self) -> list[tuple[str, dict[str, Any]]]:
        """Every policy row minted as an api key, as ``(user_id, body)`` ordered by ``user_id``.

        A row minted as an api key carries a non-null key fingerprint in ``policy_data``;
        a role-assigned account row (no fingerprint) is excluded. ``policy_data ->> %s``
        extracts the claim as text, so a missing key AND a JSON ``null`` value both yield
        SQL ``NULL`` and fall outside ``IS NOT NULL`` — the same value-not-null test the
        management surface applies. The listing diffs this against the live identity
        records to flag orphans.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT user_id, {POLICY_COLUMNS} FROM access_control_policies "  # noqa: S608 query built from constant, code-defined identifiers, not user input
                "WHERE policy_data ->> %s IS NOT NULL ORDER BY user_id",
                (KEY_FINGERPRINT_CLAIM,),
            )
            rows = await cur.fetchall()
        return [(row[0], policy_body_from_row(row[1:])) for row in rows]

    async def list_conditioned_policies(self) -> list[tuple[str, dict[str, Any]]]:
        """Every policy row with a ``condition``, given by id or inline, as ``(user_id, body)`` by ``user_id``.

        A policy written with no condition holds a JSON ``null``, a row inserted without the column an
        SQL ``NULL``; ``jsonb_typeof`` leaves both out.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT user_id, {POLICY_COLUMNS} FROM access_control_policies "  # noqa: S608 query built from constant, code-defined identifiers, not user input
                "WHERE jsonb_typeof(condition) <> 'null' ORDER BY user_id"
            )
            rows = await cur.fetchall()
        return [(row[0], policy_body_from_row(row[1:])) for row in rows]

    async def create_policy(
        self,
        user_id: str,
        scopes: list[str],
        policy_data: dict[str, Any] | None = None,
        condition: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write the policy row for a freshly-minted key and return the committed body.

        ``condition`` is the stored templated-text document (``{content|id,
        kwargs}``) or ``None``. The ``UNIQUE (user_id)`` constraint rejects a racing
        duplicate mint as the authority; that surfaces loudly (never a silent second
        row). Any supplied scope is validated against live routes and its route rows
        are locked ``FOR SHARE`` in the same transaction, so a scope's last route
        cannot be removed between the check and the write — the grant-vs-remove race is
        closed. Raises ``ValueError`` if any supplied scope has no live route.
        """
        body = {
            "scopes": scopes,
            "policy_data": policy_data or {},
            "condition": condition,
        }
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            if scopes:
                await self._lock_and_validate_scopes(cur, scopes)
            await cur.execute(
                "INSERT INTO access_control_policies (user_id, scopes, policy_data, condition) VALUES (%s, %s, %s, %s)",
                (
                    user_id,
                    scopes,
                    Json(policy_data or {}),
                    Json(condition),
                ),
            )
        return body

    async def update_policy_fields(self, user_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        """Partially update a key's POLICY fields and return the committed body (``None`` when the row is absent).

        ``None`` is a falsy sentinel the route's 404 guard tests. ``updates`` carries only the fields the caller
        actually supplied (keys ⊆ ``scopes``/``policy_data``/``condition``); an absent
        field keeps its stored value. Supplied scopes are validated against live routes
        with their route rows locked ``FOR SHARE`` in the same transaction, so a concurrent removal
        of a scope's last route serializes rather than committing against a dead
        scope. Raises ``ValueError`` if any supplied scope does not exist, or if the edit leaves
        neither a scope nor a condition (worded for a key).
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
        ):
            async with conn.transaction(), conn.cursor() as cur:
                body = await resolve_policy_update(self, cur, user_id, updates)
                if body is None:
                    return None
                refuse_empty_policy_edit(updates, body, principal=False)
                await write_policy_body(cur, user_id, body)
            return body

    async def restore_policy_body(self, user_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        """Write a prior policy ``body`` back as the enforced policy — the store side of a version rollback.

        Returns the restored body, or ``None`` if ``user_id``
        has no live policy row (a revoke deletes it, so a rollback after revoke 404s
        rather than resurrecting a revoked key). Unlike ``update_policy_fields`` the
        restored scopes are NOT re-validated against live routes: a historical body
        must restore verbatim even if a scope's route was removed afterwards (such a
        scope is inert at enforcement).

        The server-owned anchors — the per-mint key fingerprint, the owner claim and the
        ``disabled`` projection — are the fields a rollback does NOT restore from history:
        they are the live key's identity, its ownership and its principal's enabled state,
        not policy content. The live-stored values are forced onto the restored
        ``policy_data`` (restoring a historical fingerprint would revive a hook bound to a
        revoked key; the owner is immutable for the key's whole life; a principal is
        disabled or re-enabled only by its disabled writer). A never-minted row has no
        fingerprint or owner to preserve. Committed in one transaction.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
        ):
            async with conn.transaction(), conn.cursor() as cur:
                resolved = await resolve_policy_restore(cur, user_id, body)
                if resolved is None:
                    return None
                await write_policy_body(cur, user_id, resolved)
            return resolved

    async def empty_policy(self, user_id: str) -> dict[str, Any] | None:
        """Take every right off ``user_id``'s policy row, keeping only its key fingerprint and its owner claim.

        No scope and no condition is left, so every door reads the row as no key, while the row still
        says that a key was minted on it and whose it is. Returns the body left, or ``None``, nothing
        written, where there is no row.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT {POLICY_COLUMNS} FROM access_control_policies WHERE user_id = %s FOR UPDATE",  # noqa: S608 query built from constant, code-defined identifiers, not user input
                (user_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            policy_data = policy_body_from_row(row)["policy_data"]
            kept = {claim: policy_data[claim] for claim in _KEY_CLAIMS if claim in policy_data}
            body = {"scopes": [], "policy_data": kept, "condition": None}
            await write_policy_body(cur, user_id, body)
        return body

    async def delete_policy(self, user_id: str, *, fingerprint: str | None) -> bool:
        """Delete ``user_id``'s policy row where it carries the key ``fingerprint``, ``None`` for a row no key has.

        A row of another key minted on the same id stands. Returns whether a row was deleted. A real
        backend error propagates loudly.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "DELETE FROM access_control_policies "
                "WHERE user_id = %s AND policy_data ->> %s IS NOT DISTINCT FROM %s::text",
                (user_id, KEY_FINGERPRINT_CLAIM, fingerprint),
            )
            return cur.rowcount > 0

    # -- helpers -------------------------------------------------------------

    async def _lock_and_validate_scopes(self, cur: Any, scopes: list[str]) -> None:
        """Lock every route row backing the granted ``scopes`` ``FOR SHARE`` and reject any unbacked scope.

        A scope must be backed by a live (non-public) route mapping.

        The universal wildcard ``"*"`` is ALWAYS valid to write, mirroring the read
        side (``middleware`` treats ``"*"`` as "everything"): it names no routed scope,
        so validating it against the route table would reject every role template (all
        carry ``["*"]``) and brick the first-owner bootstrap. This is a scope-typo
        validator, meaningless for the wildcard; it is NOT the security boundary for
        ``"*"`` (the route-level mint rules are).

        The ``FOR SHARE`` lock is what closes the grant-vs-remove race: it conflicts
        with the exclusive lock a concurrent ``remove_scope`` or route write takes on
        those route rows, so the grant and the write serialize instead of interleaving.
        A grant that runs after the scope lost its last route sees none and raises here;
        a grant that commits first is caught by the strip that follows the write's lock.
        Callers run this inside their own transaction so the lock is held until the policy
        write commits.
        """
        public = self._settings().public_resource_id
        concrete = [scope for scope in scopes if scope != UNIVERSAL_SCOPE]
        if not concrete:
            return
        await cur.execute(
            "SELECT scope_id FROM access_control_routes WHERE scope_id = ANY(%s) AND scope_id <> %s FOR SHARE",
            (concrete, public),
        )
        live = {row[0] for row in await cur.fetchall()}
        for scope in concrete:
            if scope not in live:
                raise ValueError(f"scope {scope!r} does not exist or has no urls assigned")


def access_control_store() -> PostgresAccessControlStore:
    """Return the active access-control policy store (Postgres, the only backend)."""
    return PostgresAccessControlStore()
