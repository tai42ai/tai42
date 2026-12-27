"""A REAL Postgres exercise of the ``accounts`` backup section: the settings-tier
roster round-trips through export/import with password hashes and timestamps intact,
restore is skip-only, and an email that collides with a DIFFERENT existing user is a
per-user error the savepoint contains while its siblings still restore.

The per-user email-collision path depends on a live ``accounts_users_email_unique``
violation, which the scripted cursor can only imitate. Needs a live backend: set
``TAI42_ACCOUNTS_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres; selected without them, the tests fail."""

from __future__ import annotations

import pytest
from tai42_kit.clients import PostgresConnectionSettings

from tai42_accounts_postgres.backup import export_accounts, import_accounts
from tai42_accounts_postgres.stores import UsersStore

pytestmark = pytest.mark.integration


async def test_export_import_roundtrip_and_skip_only(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    await users.create_login("usr-alice", "alice@a-42.example", password_hash="argon2$alice")
    await users.create_login("usr-bob", "bob@a-42.example")  # a pending invite: null hash
    original = await users.get_by_user_id("usr-alice")
    assert original is not None

    payload = await export_accounts()
    assert payload["version"] == 2
    assert {u["user_id"] for u in payload["users"]} == {"usr-alice", "usr-bob"}

    # Wipe the roster (a fresh restore target) and import it back.
    await users.delete("usr-alice")
    await users.delete("usr-bob")
    assert len(await users.list()) == 0

    report = await import_accounts(payload)
    assert report.created == 2
    assert report.details["skipped_existing"] == 0
    assert report.errors == []

    restored = await users.get_by_user_id("usr-alice")
    assert restored is not None
    assert restored["password_hash"] == "argon2$alice"  # the verifier round-trips as stored
    assert restored["created_at"] == original["created_at"]  # timestamp preserved through iso round-trip

    pending = await users.get_by_user_id("usr-bob")
    assert pending is not None
    assert pending["password_hash"] is None

    # Skip-only: a second import of the same payload creates nothing.
    again = await import_accounts(payload)
    assert again.created == 0
    assert again.details["skipped_existing"] == 2
    assert again.errors == []


async def test_import_of_a_record_without_an_email_is_its_own_failure_and_its_siblings_restore(
    accounts_db: PostgresConnectionSettings,
) -> None:
    def record(user_id: str, email: str | None) -> dict[str, object]:
        return {
            "user_id": user_id,
            "email": email,
            "password_hash": f"argon2${user_id}",
            "disabled": False,
            "created_at": "2026-01-02T03:04:05+00:00",
        }

    users = [record("usr-a", "a@a-42.example"), record("usr-b", None), record("usr-c", "c@a-42.example")]
    report = await import_accounts({"version": 2, "users": users})
    assert (report.created, report.skipped) == (2, 1)
    (error,) = report.errors
    assert error.startswith("user 'usr-b': ")
    assert "argon2" not in error

    store = UsersStore(accounts_db)
    assert await store.get_by_user_id("usr-b") is None
    assert await store.get_by_user_id("usr-c") is not None


async def test_import_email_collision_is_contained_per_user(accounts_db: PostgresConnectionSettings) -> None:
    users = UsersStore(accounts_db)
    # An existing user already holds the email a payload row (with a different user_id) claims.
    await users.create_login("usr-existing", "shared@a-42.example", password_hash="argon2$existing")
    payload = {
        "version": 2,
        "users": [
            {
                "user_id": "usr-clash",
                "email": "shared@a-42.example",
                "password_hash": "argon2$clash",
                "disabled": False,
                "created_at": "2026-01-02T03:04:05+00:00",
            },
            {
                "user_id": "usr-ok",
                "email": "ok@a-42.example",
                "password_hash": "argon2$ok",
                "disabled": False,
                "created_at": "2026-01-02T03:04:05+00:00",
            },
        ],
    }

    report = await import_accounts(payload)
    assert report.created == 1  # only usr-ok landed
    assert report.details["skipped_existing"] == 0
    assert len(report.errors) == 1
    assert "usr-clash" in report.errors[0]

    assert await users.get_by_user_id("usr-clash") is None  # the savepoint rolled it back
    assert await users.get_by_user_id("usr-ok") is not None  # its sibling still restored
