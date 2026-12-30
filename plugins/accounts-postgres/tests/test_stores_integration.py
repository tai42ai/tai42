"""A REAL Postgres exercise of the account stores: the constraint-name split on a
live unique violation, opportunistic session-expiry sweeping, session revocation, and
atomic single-use/TTL invite consumption.

These need real Postgres semantics (named unique constraints, ``now()``) that the
scripted ``FakeCursor`` in :mod:`tests.conftest` can only imitate. It needs a live backend: set
``TAI42_ACCOUNTS_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, the tests fail."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from tai42_kit.clients import PostgresConnectionSettings

from tai42_accounts_postgres.stores import (
    EmailTakenError,
    InvitesStore,
    LoginExistsError,
    SessionsStore,
    UsersStore,
    new_user_id,
)

pytestmark = pytest.mark.integration


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _future(seconds: int = 3600) -> datetime:
    return _now() + timedelta(seconds=seconds)


def _past(seconds: int = 3600) -> datetime:
    return _now() - timedelta(seconds=seconds)


async def _make_user(store: UsersStore, email: str, password_hash: str | None = None) -> str:
    """Create a login row for a fresh principal id and return that id."""
    uid = new_user_id()
    await store.create_login(uid, email, password_hash)
    return uid


async def test_provider_has_login_tracks_the_row(accounts_db: PostgresConnectionSettings) -> None:
    # ``has_login`` is the ownership signal the principals door reads: True once a login row
    # exists for the principal, False otherwise. Exercised over real Postgres through the
    # provider's own ``service.users_store()`` seam (resolved to the live DB by accounts_db).
    from tai42_accounts_postgres.provider import PostgresAccountsProvider

    from .conftest import FakeProviderSettings

    provider = PostgresAccountsProvider(FakeProviderSettings())
    assert await provider.has_login("usr-nobody") is False
    uid = await _make_user(UsersStore(accounts_db), "haslogin@a-42.example", password_hash="argon2$x")
    assert await provider.has_login(uid) is True


async def test_get_member_flags_an_open_invitation(accounts_db: PostgresConnectionSettings) -> None:
    users, invites = UsersStore(accounts_db), InvitesStore(accounts_db)
    member = await _make_user(users, "member@a-42.example", password_hash="argon2$x")
    invited = await _make_user(users, "invited@a-42.example")
    await invites.create(f"th-{invited}", invited, _future())
    consumed = await _make_user(users, "consumed@a-42.example")
    await invites.create(f"th-{consumed}", consumed, _future())
    assert await invites.consume(f"th-{consumed}", _now()) == consumed

    got = await users.get_member(member)
    assert got is not None
    assert (got["user_id"], got["email"], got["invited"]) == (member, "member@a-42.example", False)
    assert got["has_password"] is True
    assert got["created_at"].tzinfo is not None
    assert (await users.get_member(invited) or {})["invited"] is True
    assert (await users.get_member(consumed) or {})["invited"] is False
    assert (await users.get_member(consumed) or {})["has_password"] is False
    assert await users.get_member("usr-nobody") is None


async def test_create_read_and_list(accounts_db: PostgresConnectionSettings) -> None:
    store = UsersStore(accounts_db)
    uid = await _make_user(store, "alice@a-42.example", password_hash="argon2$alice")

    by_email = await store.get_by_email("alice@a-42.example")
    assert by_email is not None
    assert by_email["user_id"] == uid

    by_id = await store.get_by_user_id(uid)
    assert by_id is not None
    assert by_id["email"] == "alice@a-42.example"

    listed = await store.list()
    assert [u["user_id"] for u in listed] == [uid]
    assert listed[0]["has_password"] is True


async def test_duplicate_email_maps_to_email_taken(accounts_db: PostgresConnectionSettings) -> None:
    # The live ``accounts_users_email_unique`` violation must reach the split by name.
    store = UsersStore(accounts_db)
    await _make_user(store, "alice@a-42.example")
    with pytest.raises(EmailTakenError):
        await _make_user(store, "alice@a-42.example")
    assert len(await store.list()) == 1


async def test_user_id_collision_raises_login_exists(accounts_db: PostgresConnectionSettings) -> None:
    # A real ``accounts_users_user_id_unique`` violation (same id, distinct email) is a
    # loud invariant breach: the principal owns the id, so a second login for it raises
    # rather than landing a divergent row.
    store = UsersStore(accounts_db)
    await store.create_login("usr-fixed", "alice@a-42.example")
    with pytest.raises(LoginExistsError):
        await store.create_login("usr-fixed", "bob@a-42.example")
    assert len(await store.list()) == 1


async def test_session_lifecycle_and_absolute_sweep(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    sessions = SessionsStore(accounts_db)
    uid = await _make_user(users, "alice@a-42.example", password_hash="argon2$alice")

    # An absolute-expired session, then a live mint whose opportunistic sweep reaps it.
    await sessions.create("sess-expired", uid, _past())
    await sessions.create("sess-live", uid, _future())
    assert await sessions.resolve("sess-expired") is None

    resolved = await sessions.resolve("sess-live")
    assert resolved is not None
    assert resolved["user_id"] == uid
    assert resolved["email"] == "alice@a-42.example"  # the JOIN with the user row

    before = resolved["last_seen_at"]
    await sessions.touch("sess-live", _future(120))
    after = await sessions.resolve("sess-live")
    assert after is not None
    assert after["last_seen_at"] > before

    assert await sessions.delete("sess-live") is True
    assert await sessions.delete("sess-live") is False  # already gone


async def test_session_revocation_keeps_presented_token(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    sessions = SessionsStore(accounts_db)
    uid = await _make_user(users, "alice@a-42.example")
    await sessions.create("keep", uid, _future())
    await sessions.create("drop", uid, _future())

    await sessions.delete_for_user(uid, keep_token_hash="keep")
    assert await sessions.resolve("keep") is not None
    assert await sessions.resolve("drop") is None

    await sessions.delete_for_user(uid)
    assert await sessions.resolve("keep") is None  # the sparing token is revoked too


async def test_invite_consume_is_single_use(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    invites = InvitesStore(accounts_db)
    uid = await _make_user(users, "alice@a-42.example")
    await invites.create("inv-1", uid, _future())
    assert await invites.consume("inv-1", _now()) == uid
    assert await invites.consume("inv-1", _now()) is None  # a replay finds no live row


async def test_invite_expired_is_not_consumable(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    invites = InvitesStore(accounts_db)
    uid = await _make_user(users, "alice@a-42.example")
    await invites.create("inv-ttl", uid, _future(3600))
    # A ``now`` past the invite's expiry: the TTL guard in the UPDATE predicate rejects it.
    assert await invites.consume("inv-ttl", _future(7200)) is None


async def test_invite_create_replaces_prior_for_user(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    invites = InvitesStore(accounts_db)
    uid = await _make_user(users, "alice@a-42.example")
    await invites.create("inv-old", uid, _future())
    await invites.create("inv-new", uid, _future())  # one live invite per user
    assert await invites.consume("inv-old", _now()) is None
    assert await invites.consume("inv-new", _now()) == uid


async def test_an_expired_invite_stays_listed_when_another_person_is_invited(
    accounts_db: PostgresConnectionSettings,
) -> None:
    users = UsersStore(accounts_db)
    invites = InvitesStore(accounts_db)
    expired = await _make_user(users, "alice@a-42.example")
    await invites.create("inv-expired", expired, _past())
    await invites.create("inv-other", await _make_user(users, "bob@a-42.example"), _future())

    assert "alice@a-42.example" in [row["email"] for row in await invites.list_open()]


async def test_invites_minted_at_once_for_one_person_leave_one(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    invites = InvitesStore(accounts_db)
    uid = await _make_user(users, "alice@a-42.example")
    tokens = [f"inv-{n}" for n in range(8)]
    await asyncio.gather(*(invites.create(token, uid, _future()) for token in tokens))

    assert [row["user_id"] for row in await invites.list_open()] == [uid]
    assert [await invites.consume(token, _now()) for token in tokens].count(uid) == 1


async def test_an_invite_minted_after_a_consumed_one_is_open(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    invites = InvitesStore(accounts_db)
    uid = await _make_user(users, "alice@a-42.example")
    await invites.create("inv-1", uid, _future())
    assert await invites.consume("inv-1", _now()) == uid
    await invites.create("inv-2", uid, _future())
    assert [row["user_id"] for row in await invites.list_open()] == [uid]
    assert await invites.consume("inv-2", _now()) == uid


async def test_an_invite_of_a_person_with_a_password_is_not_open(accounts_db: PostgresConnectionSettings) -> None:
    # A mint that lands between an acceptance's consume and its password leaves an unconsumed row.
    users = UsersStore(accounts_db)
    invites = InvitesStore(accounts_db)
    uid = await _make_user(users, "alice@a-42.example")
    await invites.create("inv-late", uid, _future())
    await users.set_password_hash(uid, "argon2$x")

    assert await invites.list_open() == []
    assert (await users.get_member(uid) or {})["invited"] is False
    assert await invites.consume("inv-late", _now()) is None


async def test_list_open_joins_the_invited_person_and_skips_consumed(
    accounts_db: PostgresConnectionSettings,
) -> None:
    users = UsersStore(accounts_db)
    invites = InvitesStore(accounts_db)
    pending = await _make_user(users, "pending@a-42.example")
    consumed = await _make_user(users, "consumed@a-42.example")
    exp = _future(1800)
    await invites.create("inv-pending", pending, exp)
    await invites.create("inv-consumed", consumed, _future())
    assert await invites.consume("inv-consumed", _now()) == consumed

    rows = await invites.list_open()

    # Only the open invitation is listed, carrying its person's email and its expiry.
    assert [r["user_id"] for r in rows] == [pending]
    assert rows[0]["email"] == "pending@a-42.example"
    assert rows[0]["expires_at"] == exp
