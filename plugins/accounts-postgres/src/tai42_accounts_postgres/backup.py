"""The ``accounts`` backup section — the plugin's settings-tier account roster.

Registers a section on the host's ``AppBackup`` registry (reached through the
contract facet ``tai42_app.backup``, never by importing the skeleton) so
``tai backup export/import`` carries user accounts across a deployment.

SETTINGS TIER — only ``accounts_users`` (the durable "who has an account" roster)
is exported. ``accounts_sessions`` (live logins) and ``accounts_invites`` (short-
lived pending tokens) are RUNTIME/transient and deliberately excluded, exactly as
checkpoints and conversation records are excluded from the host's own sections.

RESTORE IS SKIP-ONLY under every import mode — an existing ``user_id`` is left
untouched; only users absent on the target are created. This mirrors the access-control
section, whose credential tokens are likewise "skip-only under every mode" (a credential
is never silently overwritten by a restore).
To REPLACE an account from a backup, delete it first, then import.

``password_hash`` is a one-way VERIFIER, not a recoverable secret, so it round-trips
as stored column data — a restored user logs in with the SAME password. (The
access-control section re-mints API keys for a different reason: its export
deliberately carries NO key material at all, so there is nothing to round-trip.)
The section is ``secret=True``: the payload carries password hashes and emails.

Registration runs in an ``on_startup`` hook (the facet is wired only on a booted app)
and is idempotent, so a plugin reload cannot trip the registry's duplicate-name guard
(the host keeps ONE backup registry across reloads).
"""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg.rows import dict_row
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_kit.backup.payload import payload_timestamp, read_payload_version
from tai42_kit.backup.report import section_report
from tai42_kit.clients import PostgresConnectionSettings, client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_accounts_postgres.db import COMPONENT, accounts_store_configured

# The section name in the backup manifest + the payload schema version. A payload of
# any other version is refused loudly before any write.
_SECTION = "accounts"
_VERSION = 2


def _user_label(user: object) -> str:
    """How a report names a payload record: its user id alone, never the record."""
    return repr(user.get("user_id", "<missing user_id>") if isinstance(user, dict) else "<missing user_id>")


class _BackupUserStore:
    """The ``accounts_users`` read/restore seam for the backup section.

    Its own class so it takes explicit settings and is unit-testable against a scripted cursor,
    exactly like the stores in :mod:`tai42_accounts_postgres.stores`.
    """

    def __init__(self, settings: PostgresConnectionSettings) -> None:
        self._settings = settings

    async def export_users(self) -> list[dict[str, Any]]:
        async with (
            client_ctx(PostgresClient, self._settings) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT user_id, email, password_hash, disabled, created_at "
                "FROM accounts_users ORDER BY created_at, user_id"
            )
            rows = await cur.fetchall()
        return [
            {
                "user_id": r["user_id"],
                "email": r["email"],
                "password_hash": r["password_hash"],
                "disabled": r["disabled"],
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ]

    async def restore_users(self, users: list[dict[str, Any]]) -> BackupSectionReport:
        """Create each absent user in its own transaction (skip-only).

        An existing ``user_id`` is a clean ``details["skipped_existing"]``; a record the
        database refuses (an email a DIFFERENT existing user holds, a required value that is
        null) is a per-user error rejection (its transaction rolls back, counted in ``skipped``), so
        one bad row never poisons the rest. A failure of the database itself raises, the count of
        the users created before it kept. An error
        names the user and the kind of failure, never the record or the database's text, which
        carry the password hash. These
        are the section's OWN per-entity counts, so the ``skipped_existing`` tally rides
        ``details`` beside the typed ``created``/``skipped``/``errors``.
        """
        report = section_report(BackupSectionReport(details={"skipped_existing": 0}))
        async with (
            client_ctx(PostgresClient, self._settings) as pool,
            pool.connection() as conn,
        ):
            for user in users:
                try:
                    created = await self._create_if_absent(conn, user)
                except psycopg.IntegrityError as exc:
                    report.errors.append(f"user {_user_label(user)}: {exc.diag.constraint_name or type(exc).__name__}")
                    report.skipped += 1
                    continue
                except (
                    KeyError,
                    TypeError,
                    ValueError,
                    AttributeError,
                    # psycopg adaptation/typing deaths for JSON-representable garbage
                    # (a dict-valued email → "cannot adapt type 'dict'"; a list → a
                    # server-side DatatypeMismatch). Deliberately NOT OperationalError
                    # or broad psycopg.Error: a dead connection must fail the restore
                    # loudly, never be mislabeled "malformed row".
                    psycopg.ProgrammingError,
                    psycopg.DataError,
                ) as exc:
                    # All contained per user — an escape here loses the report and
                    # every user after this one.
                    kind = type(exc).__name__
                    detail = kind if isinstance(exc, psycopg.Error) else f"{kind}: {exc}"
                    report.errors.append(f"malformed user record {_user_label(user)}: {detail}")
                    report.skipped += 1
                    continue
                if created:
                    report.created += 1
                else:
                    report.details["skipped_existing"] += 1
        return report

    async def _create_if_absent(self, conn: Any, user: dict[str, Any]) -> bool:
        params = (
            user["user_id"],
            user["email"],
            user.get("password_hash"),
            bool(user.get("disabled", False)),
            payload_timestamp(user.get("created_at")),
        )
        async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "INSERT INTO accounts_users (user_id, email, password_hash, disabled, created_at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (user_id) DO NOTHING RETURNING user_id",
                params,
            )
            row = await cur.fetchone()
        return row is not None


async def export_accounts() -> dict[str, Any]:
    """The section exporter: the account roster.

    An empty roster when the accounts store is not configured on this deployment (no live schema
    to read).
    """
    if not accounts_store_configured():
        return {"version": _VERSION, "users": []}
    users = await _BackupUserStore(component_store_settings(COMPONENT)).export_users()
    return {"version": _VERSION, "users": users}


async def import_accounts(payload: dict[str, Any]) -> BackupSectionReport:
    """The section importer: restore absent users from ``payload`` (skip-only), returning the typed report.

    Only an archive of exactly :data:`_VERSION` is read: any other version raises
    :class:`~tai42_kit.backup.payload.BackupPayloadVersionError` before any write.
    """
    read_payload_version(payload, supported=_VERSION, section=_SECTION)
    if not accounts_store_configured():
        raise RuntimeError(
            "cannot import the accounts section: the accounts store is not configured on this deployment"
        )
    users = payload.get("users") or []
    return await _BackupUserStore(component_store_settings(COMPONENT)).restore_users(users)


@tai42_app.lifecycle.on_startup
def register_accounts_backup_section() -> None:
    """Register the ``accounts`` section once per boot.

    Idempotent: the host keeps one backup registry across reloads, so a re-run skips rather than
    tripping the duplicate-name guard.
    """
    if any(section.name == _SECTION for section in tai42_app.backup.sections()):
        return
    tai42_app.backup.register_section(_SECTION, export_accounts, import_accounts, secret=True)
