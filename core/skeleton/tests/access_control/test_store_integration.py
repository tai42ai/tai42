"""A REAL Postgres exercise of the access-control policy store: the two ``UNIQUE``
constraints as the durable authority (``user_id`` on policies, ``url`` on routes), the
scope-strip cascade running as genuine ``array_remove`` over a ``TEXT[]`` column with the
``%s = ANY(scopes)`` match, the role-pointer count through the real ``policy_data ->> key``
JSON operator, and the grant-vs-remove lock coupling under true MVCC (``FOR SHARE`` on the
route rows vs the removal's exclusive delete) — none of which a fake can exhibit.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres. Selected without them, the tests fail."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from psycopg.errors import UniqueViolation
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.accounts.errors import LastAdminError
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import poll_until
from tests._store_sql import a_statement_waits_on_a_lock, execute_store_sql

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import (
    KEEP_PATTERN,
    PostgresAccessControlStore,
    RouteChange,
    public_route,
    scope_route,
)

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresAccessControlStore, str]]:
    require_real_pg("UNIQUE constraints + array_remove + row locking")
    # This suite's autouse ``_default_database`` pins the password to a fake value for the
    # offline transport; under the live Postgres it stands down (see conftest), so the
    # operator-provided TAI_DATABASE_DEFAULT_PG_* is honored — rebuild the cached settings to
    # read it.
    reset_all_settings()
    await apply_platform_chains()
    token = f"it_{uuid.uuid4().hex[:12]}"
    await _wipe(token)
    yield PostgresAccessControlStore(), token
    await _wipe(token)


async def _wipe(token: str) -> None:
    """Delete every row this run wrote — routes/policies carry the per-run token in their
    url / scope_id / user_id — so a shared database stays isolated and a re-run starts clean."""
    await execute_store_sql(
        "DELETE FROM access_control_routes WHERE url LIKE %s OR scope_id LIKE %s", (f"%{token}%", f"%{token}%")
    )
    await execute_store_sql("DELETE FROM access_control_policies WHERE user_id LIKE %s", (f"%{token}%",))
    await execute_store_sql("DELETE FROM access_control_principals WHERE user_id LIKE %s", (f"%{token}%",))


async def test_policy_user_id_unique_constraint_is_the_authority(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    user = f"{token}-u1"
    await s.create_policy(user, [])
    # The durable ``UNIQUE (user_id)`` rejects a racing second mint of the same user — the
    # real constraint raises, not an in-process pre-check.
    with pytest.raises(UniqueViolation):
        await s.create_policy(user, [])
    assert await s.get_policy_body(user) is not None


async def test_list_minted_policies_selects_only_fingerprinted_rows(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    minted = f"{token}-minted"
    account = f"{token}-account"
    null_fp = f"{token}-null-fp"
    # A minted key carries a NON-NULL fingerprint value in its JSONB policy_data; a
    # role-assigned account row does not, and a JSON ``null`` under the claim is not a key
    # either. ``policy_data ->> claim IS NOT NULL`` (text extraction; a JSON null yields SQL
    # NULL) must select only the minted row — proven against real Postgres, no fake.
    await s.create_policy(minted, [], {KEY_FINGERPRINT_CLAIM: "fp-1"})
    await s.create_policy(account, [], {ROLE_POINTER_KEY: "reader"})
    await s.create_policy(null_fp, [], {KEY_FINGERPRINT_CLAIM: None})

    got = {uid: body for uid, body in await s.list_minted_policies() if uid in (minted, account, null_fp)}
    assert set(got) == {minted}
    assert got[minted]["policy_data"] == {KEY_FINGERPRINT_CLAIM: "fp-1"}


async def test_delete_policy_deletes_only_the_row_of_the_named_key(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    key, account, null_fp = f"{token}-key", f"{token}-account", f"{token}-null-fp"
    await s.create_policy(key, ["*"], {KEY_FINGERPRINT_CLAIM: "new"})
    await s.create_policy(account, [], {ROLE_POINTER_KEY: "reader"})
    await s.create_policy(null_fp, [], {KEY_FINGERPRINT_CLAIM: None})

    # ``IS NOT DISTINCT FROM`` over the extracted claim: another key's fingerprint and none at all both spare
    # the row, and a missing claim and a JSON ``null`` are both the row no key has.
    assert await s.delete_policy(key, fingerprint="old") is False
    assert await s.delete_policy(key, fingerprint=None) is False
    assert await s.get_policy_body(key) is not None
    assert await s.delete_policy(key, fingerprint="new") is True
    assert await s.delete_policy(account, fingerprint="new") is False
    assert await s.delete_policy(account, fingerprint=None) is True
    assert await s.delete_policy(null_fp, fingerprint=None) is True


async def test_route_url_unique_upsert_repoints_in_place(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    url = f"/{token}/x"
    await s.place_routes([scope_route(f"scope-{token}-a", url, pattern=rf"/{token}/x/\d+")])
    # ``ON CONFLICT (url)`` against the real ``UNIQUE (url)`` re-points the single row rather
    # than inserting a second: the scope changes and the dropped pattern clears.
    await s.place_routes([scope_route(f"scope-{token}-b", url)])
    assert await s.fetch_route(url) == f"scope-{token}-b"
    assert await s.get_all_existing_patterns() == {}
    scopes = await s.get_all_existing_scopes()
    assert scopes[url] == f"scope-{token}-b"


async def test_a_repoint_told_to_keep_the_pattern_moves_the_url_with_it(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    url = f"/{token}/x"
    pattern = rf"/{token}/x/\d+"
    await s.place_routes([scope_route(f"scope-{token}-a", url, pattern=pattern)])
    await s.place_routes([scope_route(f"scope-{token}-b", url, KEEP_PATTERN)])
    assert await s.fetch_route(url) == f"scope-{token}-b"
    assert (await s.get_all_existing_patterns())[url] == pattern


async def test_scope_strip_cascade_runs_as_real_array_remove(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    scope = f"scope-{token}-a"
    keep = f"scope-{token}-keep"
    user = f"{token}-u1"
    await s.place_routes([scope_route(scope, f"/{token}/a")])
    await s.place_routes([scope_route(keep, f"/{token}/keep")])
    await s.create_policy(user, [scope, keep, "*"])
    # ``remove_scope`` deletes the route (its exclusive lock) then strips the scope from every
    # policy in one ``UPDATE ... array_remove(scopes, %s) WHERE %s = ANY(scopes) RETURNING`` —
    # genuine TEXT[] semantics the fake only mimics. The wildcard and the kept scope survive.
    deleted, affected = await s.remove_scope(scope)
    assert deleted == 2  # one route row + one policy stripped
    assert affected == {user: {"scopes": [keep, "*"], "policy_data": {}, "condition": None}}
    body = await s.get_policy_body(user)
    assert body is not None
    assert body["scopes"] == [keep, "*"]


async def test_count_policies_with_role_uses_real_json_operator(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    role = f"role-{token}"
    other = f"role-{token}-other"
    # The live role pointer lands in ``policy_data`` under ``ROLE_POINTER_KEY``; the count reads
    # it through the real ``policy_data ->> key`` JSON operator, which no fake evaluates.
    await s.create_policy(f"{token}-u1", [], policy_data={ROLE_POINTER_KEY: role})
    await s.create_policy(f"{token}-u2", [], policy_data={ROLE_POINTER_KEY: role})
    await s.create_policy(f"{token}-u3", [], policy_data={ROLE_POINTER_KEY: other})
    assert await s.count_policies_with_role(role, ROLE_POINTER_KEY) == 2
    assert await s.count_policies_with_role(other, ROLE_POINTER_KEY) == 1
    assert await s.count_policies_with_role(f"role-{token}-absent", ROLE_POINTER_KEY) == 0


async def test_remove_url_cascade_reads_last_route_via_any(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    scope = f"scope-{token}-a"
    user = f"{token}-u1"
    await s.place_routes([scope_route(scope, f"/{token}/a")])
    await s.place_routes([scope_route(scope, f"/{token}/b")])
    await s.create_policy(user, [scope])
    # Two routes back the scope, so dropping one leaves it live (the emptiness
    # probe still finds ``/b``): no cascade.
    assert await s.remove_url_from_scope(f"/{token}/a") == RouteChange()
    body = await s.get_policy_body(user)
    assert body is not None
    assert body["scopes"] == [scope]
    # Dropping the last route empties the scope, so the cascade strips it from the policy.
    assert await s.remove_url_from_scope(f"/{token}/b") == RouteChange(
        emptied_scopes=(scope,), rewritten={user: {"scopes": [], "policy_data": {}, "condition": None}}
    )


async def test_a_url_moved_or_pinned_strips_the_scope_it_emptied(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    moved, pinned, user = f"scope-{token}-moved", f"scope-{token}-pinned", f"{token}-u1"
    await s.place_routes([scope_route(moved, f"/{token}/a")])
    await s.place_routes([scope_route(pinned, f"/{token}/b")])
    await s.create_policy(user, [moved, pinned, "*"])

    change = await s.place_routes([scope_route(f"scope-{token}-new", f"/{token}/a", pattern=rf"/{token}/a/\d+")])
    body = await s.get_policy_body(user)
    assert body is not None
    assert body["scopes"] == [pinned, "*"]
    assert change == RouteChange(emptied_scopes=(moved,), rewritten={user: body})

    change = await s.place_routes([public_route(f"/{token}/b")])
    body = await s.get_policy_body(user)
    assert body is not None
    assert body["scopes"] == ["*"]
    assert change == RouteChange(emptied_scopes=(pinned,), rewritten={user: body})


async def test_routes_placed_together_strip_only_the_scopes_the_whole_change_emptied(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    kept, gone_1, gone_2 = (f"scope-{token}-{name}" for name in ("kept", "gone-1", "gone-2"))
    user = f"{token}-u1"
    await s.place_routes(
        [scope_route(kept, f"/{token}/a"), scope_route(gone_1, f"/{token}/b"), scope_route(gone_2, f"/{token}/c")]
    )
    await s.create_policy(user, [kept, gone_1, gone_2])
    change = await s.place_routes(
        [
            scope_route(kept, f"/{token}/d", rf"/{token}/d/\d+"),
            scope_route(f"scope-{token}-new", f"/{token}/a"),
            public_route(f"/{token}/b"),
            scope_route(f"scope-{token}-new", f"/{token}/c"),
        ]
    )
    assert change == RouteChange(
        emptied_scopes=(gone_1, gone_2), rewritten={user: {"scopes": [kept], "policy_data": {}, "condition": None}}
    )
    mappings = await s.get_all_route_mappings()
    assert {url: value for url, value in mappings.items() if token in url} == {
        f"/{token}/a": f"scope-{token}-new",
        f"/{token}/b": access_control_settings().public_resource_id,
        f"/{token}/c": f"scope-{token}-new",
        f"/{token}/d": kept,
    }
    patterns = await s.get_all_existing_patterns()
    assert {url: pattern for url, pattern in patterns.items() if token in url} == {f"/{token}/d": rf"/{token}/d/\d+"}


async def test_the_conditioned_policies_are_every_one_with_a_condition_by_id_or_inline(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    by_id = {"id": "jq/gate", "content": None, "kwargs": {}}
    inline = {"id": None, "content": "{% include 'jq/gate' %}", "kwargs": {}}
    await s.create_policy(f"{token}-by-id", ["*"], condition=by_id)
    await s.create_policy(f"{token}-inline", ["*"], condition=inline)
    # A policy written with no condition holds a JSON null; a row inserted without the column holds an SQL one.
    await s.create_policy(f"{token}-none", ["*"])
    await execute_store_sql("INSERT INTO access_control_policies (user_id) VALUES (%s)", (f"{token}-no-column",))
    conditions = {
        user_id: body["condition"] for user_id, body in await s.list_conditioned_policies() if token in user_id
    }
    assert conditions == {f"{token}-by-id": by_id, f"{token}-inline": inline}


async def test_grant_and_remove_serialize_under_row_lock_coupling(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    """Grant a scope while its last route is being removed, concurrently, against real
    Postgres. The grant locks the route row ``FOR SHARE`` while it validates + writes; the
    removal takes the conflicting exclusive lock when it deletes that row — so the two
    SERIALIZE on genuine MVCC. Whichever wins, the durable invariant holds: no policy keeps a
    scope with no backing route. Either the grant commits first (the removal's post-delete
    cascade then strips the freshly-granted scope) or the removal commits first (the grant's
    ``FOR SHARE`` finds no route and raises ``ValueError`` — no row written)."""
    s, token = store
    scope = f"scope-{token}-race"
    user = f"{token}-u1"
    await s.place_routes([scope_route(scope, f"/{token}/race")])

    async def _grant() -> None:
        # The removal may commit first: the scope then has no live route, so the grant is
        # fail-closed (``create_policy`` raises ``ValueError``) and writes no row — a durable
        # policy never holds a routeless scope.
        with contextlib.suppress(ValueError):
            await s.create_policy(user, [scope])

    await asyncio.gather(_grant(), s.remove_scope(scope))

    # The route is gone regardless of order, and any policy that landed does NOT carry the
    # removed scope — the exact invariant the lock coupling protects.
    assert scope not in (await s.get_all_existing_scopes()).values()
    body = await s.get_policy_body(user)
    if body is not None:
        assert scope not in body["scopes"]


async def test_a_grant_and_a_move_of_the_scope_s_last_url_serialize(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    """A grant of a scope beside the move of its last url to another one. The grant shares the
    lock on the route row the move takes whole, so one waits for the other and no policy is left
    holding the scope with no address."""
    s, token = store
    scope = f"scope-{token}-race"
    user = f"{token}-u1"
    await s.place_routes([scope_route(scope, f"/{token}/race")])

    async def _grant() -> None:
        with contextlib.suppress(ValueError):
            await s.create_policy(user, [scope])

    await asyncio.gather(_grant(), s.place_routes([scope_route(f"scope-{token}-new", f"/{token}/race")]))

    assert await s.fetch_route(f"/{token}/race") == f"scope-{token}-new"
    body = await s.get_policy_body(user)
    assert body is None or scope not in body["scopes"]


async def test_a_move_waits_for_the_grant_that_holds_the_scope_s_route_and_strips_it(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    scope = f"scope-{token}-race"
    user = f"{token}-u1"
    await s.place_routes([scope_route(scope, f"/{token}/race")])
    async with s._pool() as pool, pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await s._lock_and_validate_scopes(cur, [scope])
        move = asyncio.create_task(s.place_routes([scope_route(f"scope-{token}-new", f"/{token}/race")]))
        await poll_until(a_statement_waits_on_a_lock)
        await cur.execute("INSERT INTO access_control_policies (user_id, scopes) VALUES (%s, %s)", (user, [scope, "*"]))
    change = await move
    assert change.emptied_scopes == (scope,)
    assert change.rewritten[user]["scopes"] == ["*"]
    body = await s.get_policy_body(user)
    assert body is not None
    assert body["scopes"] == ["*"]


@pytest.mark.parametrize(
    ("first", "second"), [("move", "move"), ("remove", "remove"), ("move", "remove"), ("remove", "move")]
)
async def test_two_writes_that_take_a_scope_s_last_two_urls_strip_it(
    store: tuple[PostgresAccessControlStore, str], monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    """The second write starts while the first has written and not committed: it waits for the first,
    then finds the scope with no url left."""
    s, token = store
    scope, user = f"scope-{token}-race", f"{token}-u1"
    await s.place_routes([scope_route(scope, f"/{token}/a"), scope_route(scope, f"/{token}/b")])
    await s.create_policy(user, [scope, "*"])

    async def _write(by: PostgresAccessControlStore, kind: str, url: str) -> RouteChange | None:
        if kind == "remove":
            return await by.remove_url_from_scope(url)
        return await by.place_routes([scope_route(f"scope-{token}-new", url)])

    held = PostgresAccessControlStore()
    strip = held._strip_emptied_scopes
    others: list[asyncio.Task[RouteChange | None]] = []

    async def _strip_then_meet_the_other(cur: Any, left: set[str]) -> RouteChange:
        change = await strip(cur, left)
        other = asyncio.create_task(_write(s, second, f"/{token}/b"))
        others.append(other)

        async def _waits_or_ended() -> bool:
            return other.done() or await a_statement_waits_on_a_lock()

        await poll_until(_waits_or_ended)
        return change

    monkeypatch.setattr(held, "_strip_emptied_scopes", _strip_then_meet_the_other)
    assert await _write(held, first, f"/{token}/a") == RouteChange()
    change = await others[0]

    assert scope not in (await s.get_all_existing_scopes()).values()
    body = await s.get_policy_body(user)
    assert body is not None
    assert body["scopes"] == ["*"]
    assert change == RouteChange(emptied_scopes=(scope,), rewritten={user: body})


async def test_an_unpin_beside_a_write_of_the_same_url_waits_and_leaves_the_new_scope(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    url, scope = f"/{token}/a", f"scope-{token}-new"
    await s.place_routes([public_route(url)])
    async with s._pool() as pool, pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await s._lock_routes(cur, [url])
        unpin = asyncio.create_task(s.unpin_public_route(url))
        await poll_until(a_statement_waits_on_a_lock)
        await cur.execute("UPDATE access_control_routes SET scope_id = %s WHERE url = %s", (scope, url))
    assert await unpin is False
    assert await s.fetch_route(url) == scope


@pytest.mark.parametrize("user_id_suffix", ["auth0|abc:123", "user@example.com", "naïve-Ünïcode"])
async def test_oidc_subject_and_metachar_scope_round_trip(
    store: tuple[PostgresAccessControlStore, str], user_id_suffix: str
) -> None:
    s, token = store
    user = f"{token}-{user_id_suffix}"
    scope = f"team:{token}@x"
    url = f"/{token}/s"
    # Postgres identities are parameterized COLUMN values, so a subject / scope carrying
    # ``:``/``@``/unicode is a plain bound value with no key-encoding hazard — the real driver
    # round-trips it verbatim, no charset guard.
    await s.place_routes([scope_route(scope, url)])
    await s.create_policy(user, [scope])
    assert await s.fetch_route(url) == scope
    body = await s.get_policy_body(user)
    assert body is not None
    assert body["scopes"] == [scope]


async def test_settings_public_marker_excluded_by_real_filter(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    public = access_control_settings().public_resource_id
    await s.place_routes([scope_route(f"scope-{token}-a", f"/{token}/a")])
    await s.place_routes([public_route(f"/{token}/open")])
    # The ``scope_id <> marker`` filter runs in SQL: the public row is absent from the scope
    # enumeration but present in the full mapping a backup round-trips.
    scopes = await s.get_all_existing_scopes()
    mappings = await s.get_all_route_mappings()
    assert scopes.get(f"/{token}/a") == f"scope-{token}-a"
    assert f"/{token}/open" not in scopes
    assert mappings[f"/{token}/open"] == public
    assert f"/{token}/open" in await s.get_public_route_pins()


# -- principals (real Postgres) ----------------------------------------------


async def _create_principal(
    s: PostgresAccessControlStore, user_id: str, kind: str, display_name: str, created_by: str | None
) -> dict[str, Any]:
    async with s.principal_guard_txn() as guard:
        return await guard.create_principal(user_id, kind, display_name, created_by)


async def _set_disabled(s: PostgresAccessControlStore, user_id: str, disabled: bool) -> dict[str, Any]:
    async with s.principal_guard_txn() as guard:
        return await guard.set_disabled(user_id, disabled)


async def test_principal_crud_round_trips(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    uid = f"{token}-p1"
    created = await _create_principal(s, uid, "service", "A Service", f"{token}-admin")
    assert created["user_id"] == uid
    assert created["kind"] == "service"
    assert created["display_name"] == "A Service"
    assert created["created_by"] == f"{token}-admin"
    assert created["disabled"] is False
    assert created["created_at"] is not None

    got = await s.get_principal(uid)
    assert got is not None
    assert got["user_id"] == uid
    assert any(p["user_id"] == uid for p in await s.list_principals())
    assert await s.any_added_principal_exists() is True

    renamed = await s.update_principal_display_name(uid, "Renamed")
    assert renamed is not None
    assert renamed["display_name"] == "Renamed"

    assert await s.delete_principal(uid) is True
    assert await s.get_principal(uid) is None
    assert await s.delete_principal(uid) is False


async def test_guard_create_principal_duplicate_raises_valueerror(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    uid = f"{token}-dup"
    await _create_principal(s, uid, "human", "X", None)
    # The durable PRIMARY KEY (user_id) rejects a racing second create as the authority.
    with pytest.raises(ValueError, match="already exists"):
        await _create_principal(s, uid, "human", "X", None)


async def test_create_first_principal_inserts_only_when_no_added_principal_exists(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    # The read-then-insert under the advisory lock keys on a table holding no added principal; this
    # test owns the integration DB, so it clears the table to exercise the first-owner mint.
    await execute_store_sql("DELETE FROM access_control_principals")
    try:
        async with s.principal_guard_txn() as guard:
            await guard.create_deployment_principal()
        assert await s.any_added_principal_exists() is False
        owner = f"{token}-owner"
        first = await s.create_first_principal(owner, "human", "Owner")
        assert first is not None
        assert first["user_id"] == owner
        assert first["created_by"] is None
        assert await s.any_added_principal_exists() is True
        # A second attempt finds an added principal present and returns None (the door's 409).
        assert await s.create_first_principal(f"{token}-owner2", "human", "Owner2") is None
    finally:
        await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = %s", (DEPLOYMENT_PRINCIPAL,))


async def test_guard_set_disabled_writes_both_homes(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    uid = f"{token}-dis"
    await _create_principal(s, uid, "human", "D", None)
    await s.create_policy(uid, ["*"])
    committed = await _set_disabled(s, uid, True)
    # The one writer of the flag moves BOTH homes in one transaction.
    assert committed["policy_data"]["disabled"] is True
    principal = await s.get_principal(uid)
    policy = await s.get_policy_body(uid)
    assert principal is not None
    assert policy is not None
    assert principal["disabled"] is True
    assert policy["policy_data"]["disabled"] is True
    await _set_disabled(s, uid, False)
    principal = await s.get_principal(uid)
    policy = await s.get_policy_body(uid)
    assert principal is not None
    assert policy is not None
    assert principal["disabled"] is False
    assert "disabled" not in policy["policy_data"]


async def test_guard_set_disabled_unknown_principal_raises(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    with pytest.raises(KeyError, match="unknown principal"):
        await _set_disabled(s, f"{token}-ghost", True)


async def _add_principal_with_policy(s: PostgresAccessControlStore, uid: str, *, admin: bool, disabled: bool) -> None:
    """Create a principal and its own policy row: admin ⇒ condition-free ``['*']``."""
    await _create_principal(s, uid, "service", uid, None)
    await execute_store_sql(
        "INSERT INTO access_control_policies (user_id, scopes, policy_data, condition) "
        "VALUES (%s, '{*}', '{}', %s::jsonb)",
        (uid, None if admin else '{"content": "true"}'),
    )
    if disabled:
        await _set_disabled(s, uid, True)


async def _guarded(change: str, s: PostgresAccessControlStore, user_id: str) -> str:
    """Run one guarded change the way every door composes it: the last-admin rule, then the write.

    ``change`` is ``"delete"``, ``"disable"`` or ``"demote"`` (a condition put on the
    principal's own ``['*']`` policy, so it is no longer admin-shaped). Returns the change's
    name, ``"refused"`` (the last enabled admin) or ``"gone"`` (the row vanished under the
    race). The re-read, the count and the write all run on the guard's advisory-locked cursor.
    """
    async with s.principal_guard_txn() as guard:
        if await guard.read(user_id) is None:
            return "gone"
        try:
            if change == "delete":
                await guard.refuse_if_last_admin(user_id)
                await guard.delete(user_id)
            elif change == "disable":
                await guard.refuse_if_last_admin(user_id)
                await guard.set_disabled(user_id, True)
            else:
                await guard.update_policy_fields(user_id, {"condition": {"content": "true"}})
        except LastAdminError:
            return "refused"
        return change


async def test_guard_counts_only_enabled_admins(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    a1, a2 = f"{token}-a1", f"{token}-a2"
    editor, off = f"{token}-editor", f"{token}-off"
    await _add_principal_with_policy(s, a1, admin=True, disabled=False)
    await _add_principal_with_policy(s, a2, admin=True, disabled=False)
    await _add_principal_with_policy(s, editor, admin=False, disabled=False)  # ['*'] under a condition — not admin
    await _add_principal_with_policy(s, off, admin=True, disabled=True)  # admin but disabled
    # From a1's view exactly one OTHER enabled admin (a2) counts; the conditioned editor and
    # the disabled admin are excluded by the shared predicate and the enabled filter.
    async with s.principal_guard_txn() as guard:
        assert await guard.count_other_enabled_admins([a1]) == 1
        assert await guard.count_other_enabled_admins([a1, a2]) == 0
    # Delete a2 and a1 becomes the last enabled admin.
    await s.delete_principal(a2)
    async with s.principal_guard_txn() as guard:
        assert await guard.count_other_enabled_admins([a1]) == 0


async def test_concurrent_delete_principal_one_wins(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    uid = f"{token}-dup"
    await _create_principal(s, uid, "service", "Dup", None)
    # Two racing deletes of the SAME principal: the row's own delete rowcount is the
    # authority, so exactly one reports True and the other False — a loud, consistent
    # outcome, never a double success.
    first, second = await asyncio.gather(s.delete_principal(uid), s.delete_principal(uid))
    assert {first, second} == {True, False}
    assert await s.get_principal(uid) is None


async def test_concurrent_guarded_delete_of_two_last_admins_one_refused(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    """Two concurrent guarded deletes of the two DIFFERENT last enabled admins: the advisory
    lock serializes them, so the first commits and the second re-counts committed state and is
    refused — never both, which would strand the deployment with zero enabled admins. This is
    the race the non-atomic count-then-delete lost: each isolated delete sees one other admin
    and passes, so without the shared-lock guard both would commit."""
    s, token = store
    a1, a2 = f"{token}-a1", f"{token}-a2"
    await _add_principal_with_policy(s, a1, admin=True, disabled=False)
    await _add_principal_with_policy(s, a2, admin=True, disabled=False)
    r1, r2 = await asyncio.gather(_guarded("delete", s, a1), _guarded("delete", s, a2))
    assert {r1, r2} == {"delete", "refused"}
    survivors = [p for p in await s.list_principals() if p["user_id"] in (a1, a2)]
    assert len(survivors) == 1
    survivor = survivors[0]
    assert survivor["disabled"] is False
    # The survivor is still an enabled admin — the invariant the guard protects holds.
    async with s.principal_guard_txn() as guard:
        assert await guard.target_is_enabled_admin(survivor["user_id"]) is True


async def test_concurrent_guarded_disable_of_two_last_admins_one_refused(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    """The disable mirror of the delete race: two concurrent guarded disables of the two
    DIFFERENT last enabled admins serialize on the advisory lock, so exactly one is disabled
    and the other refused — one enabled admin always remains."""
    s, token = store
    a1, a2 = f"{token}-a1", f"{token}-a2"
    await _add_principal_with_policy(s, a1, admin=True, disabled=False)
    await _add_principal_with_policy(s, a2, admin=True, disabled=False)
    r1, r2 = await asyncio.gather(_guarded("disable", s, a1), _guarded("disable", s, a2))
    assert {r1, r2} == {"disable", "refused"}
    enabled_admins = []
    for uid in (a1, a2):
        principal = await s.get_principal(uid)
        assert principal is not None
        if not principal["disabled"]:
            enabled_admins.append(uid)
    assert len(enabled_admins) == 1


async def test_concurrent_demote_and_disable_of_the_last_two_admins_one_refused(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    """A demotion of one and a disable of the other of the last two enabled admins serialize on
    the one advisory lock: exactly one change commits and the other is refused, so one enabled
    admin always remains."""
    s, token = store
    a1, a2 = f"{token}-a1", f"{token}-a2"
    await _add_principal_with_policy(s, a1, admin=True, disabled=False)
    await _add_principal_with_policy(s, a2, admin=True, disabled=False)
    r1, r2 = await asyncio.gather(_guarded("demote", s, a1), _guarded("disable", s, a2))
    assert sorted([r1, r2]).count("refused") == 1
    async with s.principal_guard_txn() as guard:
        standing = [
            uid
            for uid in (a1, a2)
            if not (await guard.read(uid) or {}).get("disabled") and await guard.target_is_enabled_admin(uid)
        ]
    assert len(standing) == 1


async def test_a_refused_demotion_writes_nothing(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    a1 = f"{token}-a1"
    await _add_principal_with_policy(s, a1, admin=True, disabled=False)
    with pytest.raises(LastAdminError):
        async with s.principal_guard_txn() as guard:
            await guard.restore_policy_body(a1, {"scopes": [], "policy_data": {}, "condition": None})
    assert await s.get_policy_body(a1) == {"scopes": ["*"], "policy_data": {}, "condition": None}


async def test_a_policy_edit_never_changes_a_principals_disabled_state(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    """The ``disabled`` marker is carried from the stored row on a guarded edit: clearing
    ``policy_data`` keeps a disabled principal disabled, and writing a marker that differs from
    the stored state is refused with nothing written, whatever the admin count."""
    s, token = store
    a1, a2 = f"{token}-a1", f"{token}-a2"
    await _add_principal_with_policy(s, a1, admin=True, disabled=False)
    with pytest.raises(ValueError, match="'disabled' is not policy content"):
        async with s.principal_guard_txn() as guard:
            await guard.update_policy_fields(a1, {"policy_data": {"disabled": True}})
    assert await s.get_policy_body(a1) == {"scopes": ["*"], "policy_data": {}, "condition": None}

    await _add_principal_with_policy(s, a2, admin=True, disabled=False)
    with pytest.raises(ValueError, match="'disabled' is not policy content"):
        async with s.principal_guard_txn() as guard:
            await guard.update_policy_fields(a2, {"policy_data": {"disabled": True}})
    assert await s.get_policy_body(a2) == {"scopes": ["*"], "policy_data": {}, "condition": None}

    await _set_disabled(s, a2, True)
    async with s.principal_guard_txn() as guard:
        committed = await guard.update_policy_fields(a2, {"policy_data": {}})
    assert committed == {"scopes": ["*"], "policy_data": {"disabled": True}, "condition": None}
    assert await s.get_policy_body(a2) == committed
    principal = await s.get_principal(a2)
    assert principal is not None
    assert principal["disabled"] is True


async def test_a_rollback_never_changes_a_principals_disabled_state(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    """A rollback restores policy content with the live marker forced on: a historical marker on
    an enabled principal is dropped (no last-admin refusal, the principal stays enabled), and a
    disabled principal keeps its marker."""
    s, token = store
    a1, a2 = f"{token}-a1", f"{token}-a2"
    await _add_principal_with_policy(s, a1, admin=True, disabled=False)
    async with s.principal_guard_txn() as guard:
        restored = await guard.restore_policy_body(
            a1, {"scopes": ["*"], "policy_data": {"disabled": True, "note": "v1"}, "condition": None}
        )
    assert restored == {"scopes": ["*"], "policy_data": {"note": "v1"}, "condition": None}
    assert await s.get_policy_body(a1) == restored

    await _add_principal_with_policy(s, a2, admin=True, disabled=True)
    async with s.principal_guard_txn() as guard:
        restored = await guard.restore_policy_body(a2, {"scopes": ["*"], "policy_data": {}, "condition": None})
    assert restored == {"scopes": ["*"], "policy_data": {"disabled": True}, "condition": None}
    assert await s.get_policy_body(a2) == restored
    for uid, disabled in ((a1, False), (a2, True)):
        principal = await s.get_principal(uid)
        assert principal is not None
        assert principal["disabled"] is disabled


async def test_a_key_row_policy_edit_refuses_the_disabled_marker(store: tuple[PostgresAccessControlStore, str]) -> None:
    """The plain store path holds the same rule on a key row: the marker is refused on edit and
    dropped on rollback."""
    s, token = store
    key = f"{token}-key"
    await s.create_policy(key, [], {KEY_FINGERPRINT_CLAIM: "fp-1"})
    with pytest.raises(ValueError, match="'disabled' is not policy content"):
        await s.update_policy_fields(key, {"policy_data": {"disabled": True}})
    restored = await s.restore_policy_body(key, {"scopes": [], "policy_data": {"disabled": True}, "condition": None})
    assert restored == {"scopes": [], "policy_data": {KEY_FINGERPRINT_CLAIM: "fp-1"}, "condition": None}
    assert await s.get_policy_body(key) == restored


async def test_guard_write_policy_creates_the_row_when_absent(store: tuple[PostgresAccessControlStore, str]) -> None:
    s, token = store
    uid = f"{token}-fresh"
    await _create_principal(s, uid, "human", uid, None)
    body = {"scopes": ["*"], "policy_data": {ROLE_POINTER_KEY: "editor"}, "condition": {"content": "true"}}
    async with s.principal_guard_txn() as guard:
        await guard.write_policy(uid, body)
    assert await s.get_policy_body(uid) == body
    body["policy_data"] = {ROLE_POINTER_KEY: "viewer"}
    async with s.principal_guard_txn() as guard:
        await guard.write_policy(uid, body)
    assert (await s.get_policy_body(uid) or {})["policy_data"] == {ROLE_POINTER_KEY: "viewer"}


async def test_principal_policies_reads_every_principal_in_one_query(
    store: tuple[PostgresAccessControlStore, str],
) -> None:
    s, token = store
    admin, editor, bare = f"{token}-admin", f"{token}-editor", f"{token}-bare"
    await _add_principal_with_policy(s, admin, admin=True, disabled=False)
    await _add_principal_with_policy(s, editor, admin=False, disabled=False)
    await _create_principal(s, bare, "service", bare, None)
    policies = await s.principal_policies([admin, editor, bare, f"{token}-ghost"])
    assert set(policies) == {admin, editor, bare}
    assert policies[admin] == {"scopes": ["*"], "policy_data": {}, "condition": None}
    assert policies[editor]["condition"] == {"content": "true"}
    assert policies[bare] == {"scopes": [], "policy_data": {}, "condition": None}
