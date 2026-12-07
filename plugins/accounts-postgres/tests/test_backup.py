"""The ``accounts`` backup section: export shape, skip-only restore, version refusal,
and idempotent secret registration — against a scripted cursor (real SQL is the
plugin's e2e concern), mirroring :mod:`tests.test_stores`."""

from __future__ import annotations

import types
from datetime import UTC, datetime

import pytest
from tai42_kit.backup.payload import BackupPayloadVersionError
from tai42_kit.clients import PostgresConnectionSettings
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_accounts_postgres import backup
from tai42_accounts_postgres.backup import (
    _BackupUserStore,
    export_accounts,
    import_accounts,
)

from .conftest import FakeUniqueViolation, ScriptedPg


def _pg(monkeypatch, pg: ScriptedPg) -> None:
    monkeypatch.setattr(backup, "client_ctx", client_ctx_yielding(pg))


def _settings() -> PostgresConnectionSettings:
    return PostgresConnectionSettings()


def _row(user_id: str, email: str) -> dict:
    return {
        "user_id": user_id,
        "email": email,
        "password_hash": "argon2$hash",
        "disabled": False,
        "created_at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    }


def _payload_user(user_id: str, email: str) -> dict:
    """One user as an exported payload carries it: the timestamp as an ISO string."""
    return _row(user_id, email) | {"created_at": "2026-01-02T03:04:05+00:00"}


async def test_export_users_shape(monkeypatch):
    pg = ScriptedPg(fetches=[[_row("usr-a", "a@x.io"), _row("usr-b", "b@x.io")]])
    _pg(monkeypatch, pg)
    users = await _BackupUserStore(_settings()).export_users()
    assert [u["user_id"] for u in users] == ["usr-a", "usr-b"]
    assert users[0]["password_hash"] == "argon2$hash"  # the verifier round-trips as stored
    assert users[0]["created_at"] == "2026-01-02T03:04:05+00:00"  # JSON-safe iso string
    assert set(users[0]) == {"user_id", "email", "password_hash", "disabled", "created_at"}
    # settings tier only — sessions/invites are never queried
    assert all("accounts_users" in sql and "accounts_sessions" not in sql for sql, _ in pg.executed)


async def test_export_accounts_empty_when_unconfigured(monkeypatch):
    monkeypatch.setattr(backup, "accounts_store_configured", lambda: False)
    assert await export_accounts() == {"version": 2, "users": []}


async def test_export_accounts_wraps_version(monkeypatch):
    monkeypatch.setattr(backup, "accounts_store_configured", lambda: True)
    monkeypatch.setattr(backup, "component_store_settings", lambda _c: _settings())
    _pg(monkeypatch, ScriptedPg(fetches=[[_row("usr-a", "a@x.io")]]))
    out = await export_accounts()
    assert out["version"] == 2
    assert len(out["users"]) == 1


async def test_restore_creates_absent_and_skips_existing(monkeypatch):
    # user-a absent (RETURNING yields a row) → created; user-b present (DO NOTHING → None) → skipped.
    pg = ScriptedPg(fetches=[{"user_id": "usr-a"}, None])
    _pg(monkeypatch, pg)
    report = await _BackupUserStore(_settings()).restore_users(
        [_payload_user("usr-a", "a@x.io"), _payload_user("usr-b", "b@x.io")]
    )
    assert (report.created, report.details["skipped_existing"], report.errors) == (1, 1, [])
    assert all("ON CONFLICT (user_id) DO NOTHING" in sql for sql, _ in pg.executed)


async def test_restore_email_collision_is_a_per_user_error(monkeypatch):
    pg = ScriptedPg(errors=[FakeUniqueViolation("accounts_users_email_unique")])
    _pg(monkeypatch, pg)
    report = await _BackupUserStore(_settings()).restore_users([_payload_user("usr-a", "taken@x.io")])
    assert report.created == 0
    assert report.details["skipped_existing"] == 0
    assert report.errors == ["user 'usr-a': accounts_users_email_unique"]


async def test_import_refuses_a_newer_version():
    with pytest.raises(BackupPayloadVersionError, match="newer than this build supports"):
        await import_accounts({"version": 99, "users": []})
    # A missing version is its own refusal.
    with pytest.raises(BackupPayloadVersionError, match="no valid version"):
        await import_accounts({"users": []})


async def test_import_refuses_a_version_1_archive_before_any_write(monkeypatch):
    # A version-1 archive carries a per-user role the current format does not: refused
    # loudly, naming the version, before the store is even reached.
    pg = ScriptedPg()
    _pg(monkeypatch, pg)
    monkeypatch.setattr(backup, "accounts_store_configured", lambda: True)
    monkeypatch.setattr(backup, "component_store_settings", lambda _c: _settings())
    with pytest.raises(BackupPayloadVersionError, match="version 1 predates") as raised:
        await import_accounts({"version": 1, "users": [_payload_user("usr-a", "a@x.io") | {"role": "admin"}]})
    assert "recreate the archive from a deployment on the current baseline" in str(raised.value)
    assert pg.executed == []


async def test_import_refused_when_unconfigured(monkeypatch):
    # A valid-version payload still refuses loudly when the store is not configured.
    monkeypatch.setattr(backup, "accounts_store_configured", lambda: False)
    with pytest.raises(RuntimeError, match="not configured"):
        await import_accounts({"version": 2, "users": [_payload_user("usr-a", "a@x.io")]})


def test_registration_is_idempotent_and_secret(monkeypatch):
    class _FakeBackup:
        def __init__(self):
            self.registered: list[tuple] = []

        def sections(self):
            return [types.SimpleNamespace(name=n) for (n, *_rest) in self.registered]

        def register_section(self, name, exporter, importer, *, secret=False):
            self.registered.append((name, exporter, importer, secret))

    fake = _FakeBackup()
    monkeypatch.setattr(backup, "tai42_app", types.SimpleNamespace(backup=fake))
    backup.register_accounts_backup_section()
    assert fake.registered == [("accounts", export_accounts, import_accounts, True)]
    backup.register_accounts_backup_section()  # a reload must not double-register
    assert len(fake.registered) == 1


async def test_restore_contains_a_malformed_created_at_per_user(monkeypatch):
    # A non-ISO created_at (hand-edited/foreign payload) must be a PER-USER error —
    # before the fix the ValueError escaped restore_users and rolled back the whole
    # restore transaction, losing every already-created sibling and the report.
    pg = ScriptedPg(fetches=[{"user_id": "usr-b"}])
    _pg(monkeypatch, pg)
    bad = _payload_user("usr-a", "a@x.io") | {"created_at": "not-a-timestamp"}
    report = await _BackupUserStore(_settings()).restore_users([bad, _payload_user("usr-b", "b@x.io")])
    assert report.created == 1
    assert len(report.errors) == 1
    assert "usr-a" in report.errors[0]


async def test_restore_defaults_a_missing_created_at_to_now(monkeypatch):
    # A missing created_at must become a real datetime — an explicit SQL NULL on the
    # NOT NULL column raises NotNullViolation; it never "defers to the default".
    pg = ScriptedPg(fetches=[{"user_id": "usr-a"}])
    _pg(monkeypatch, pg)
    absent = {k: v for k, v in _payload_user("usr-a", "a@x.io").items() if k != "created_at"}
    report = await _BackupUserStore(_settings()).restore_users([absent])
    assert report.created == 1
    sent = pg.executed[-1][1][-1]  # the created_at param of the INSERT
    assert isinstance(sent, datetime)
    assert sent.tzinfo is not None


async def test_import_refuses_bool_and_non_positive_versions():
    # bool is an int subclass — True must not pass as version 1.
    for version in (True, False, 0, -1):
        with pytest.raises(BackupPayloadVersionError, match="no valid version"):
            await import_accounts({"version": version, "users": []})


async def test_restore_contains_psycopg_adaptation_errors_per_user(monkeypatch):
    # A dict/list-typed field survives params-building and dies in cur.execute as a
    # psycopg ProgrammingError ("cannot adapt type 'dict'") — before the fix that
    # escaped the catch and rolled back the whole restore. The report names the
    # user_id only, never the record repr (it carries the password hash).
    import psycopg as _psycopg

    class FakeAdaptError(_psycopg.ProgrammingError):
        pass

    pg = ScriptedPg(errors=[FakeAdaptError("cannot adapt type 'dict'")], fetches=[{"user_id": "usr-b"}])
    _pg(monkeypatch, pg)
    bad = _payload_user("usr-a", "a@x.io") | {"email": {"x": 1}}
    report = await _BackupUserStore(_settings()).restore_users([bad, _payload_user("usr-b", "b@x.io")])
    assert report.created == 1
    assert len(report.errors) == 1
    assert "usr-a" in report.errors[0]
    assert "argon2" not in report.errors[0]  # never the record repr


def test_package_imports_before_bind():
    """The package __init__ must never touch the bound tai42_app handle: tests and
    tooling import it cold, and the arming import homed in __init__ crashed every
    pre-bind importer (the PR #120 e2e collection failure). Subprocess = a truly
    unbound handle."""
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-c", "import tai42_accounts_postgres"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
