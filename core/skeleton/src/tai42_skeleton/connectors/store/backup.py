"""Store-level backup export/import for the connector Postgres tables.

These helpers work below the network-gated service layer; no provider re-probe, no
OAuth replay. Three independent section pairs cover connector state:

  * categories — the public, secret-free ``connector_category`` grouping rows, read
    and written at the SQL layer.
  * connections — each connection's facts in clear and the AES-GCM ciphertext of its
    secrets verbatim (base64, NEVER decrypted), read and restored through the
    token store's own full-listing and restore methods.
  * OAuth clients — the stored manual and dynamic client rows, each carrying its sealed
    credentials verbatim (base64, NEVER decrypted) under its original ``client_row_id``
    (the blob is sealed to it), read and restored through the client store's own
    enumeration and restore methods.

KEK constraint: a restore is usable only under the SAME ``CONNECTORS_KEK``; under a
different KEK the ciphertext is intact but undecryptable and the load path fails loudly
on first use — never a working-looking-but-dead token.
"""

from __future__ import annotations

import base64
from datetime import datetime
from typing import Any, Literal

from tai42_contract.backup import BackupSectionReport
from tai42_contract.connectors.models import ConnectionFacts
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.client_store import StoredClientRow
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.db import SKELETON_COMPONENT


def _empty_report() -> BackupSectionReport:
    # ``skipped_existing`` (rows left untouched under ``skip``) is this section's own
    # count, so it rides ``details``.
    return BackupSectionReport(details={"skipped_existing": 0})


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _when(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


# -- connector_category (public, secret-free) --------------------------------


async def export_connector_categories() -> dict[str, Any]:
    """Export the ``connector_category`` grouping rows as a faithful row copy.

    ``created_at`` is carried so the original creation time survives a round-trip.
    """
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        read_connection(pool) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            "SELECT id, display_name, sort_order, created_at FROM connector_category ORDER BY sort_order, id"
        )
        categories = [
            {
                "id": category_id,
                "display_name": display_name,
                "sort_order": sort_order,
                "created_at": created_at.isoformat(),
            }
            for category_id, display_name, sort_order, created_at in await cur.fetchall()
        ]
    return {"categories": categories}


async def import_connector_categories(
    payload: dict[str, Any], mode: Literal["skip", "overwrite"] = "skip"
) -> BackupSectionReport:
    """Restore the ``connector_category`` grouping rows, keyed by ``id``.

    Under ``overwrite`` each row is an ``ON CONFLICT (id) DO UPDATE``; under ``skip`` an
    already-present id is left untouched. ``created_at`` is written on INSERT and immutable,
    so the ``DO UPDATE`` branch leaves the existing value untouched.
    """
    report = _empty_report()
    categories = payload.get("categories") or []

    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.cursor() as cur,
    ):
        # Current keys drive the created-vs-updated report counts only, not the write.
        await cur.execute("SELECT id FROM connector_category")
        existing_categories = {row[0] for row in await cur.fetchall()}

        for category in categories:
            if category["id"] in existing_categories and mode == "skip":
                report.details["skipped_existing"] += 1
                continue
            await cur.execute(
                "INSERT INTO connector_category (id, display_name, sort_order, created_at) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE "
                "SET display_name = EXCLUDED.display_name, sort_order = EXCLUDED.sort_order",
                (
                    category["id"],
                    category["display_name"],
                    category["sort_order"],
                    datetime.fromisoformat(category["created_at"]),
                ),
            )
            _count(report, category["id"] in existing_categories)

    return report


# -- connector_connections (facts and sealed secrets, secret) ----------------


async def export_connector_connections() -> list[dict[str, Any]]:
    """Export every connection: its facts, its session's end, and its sealed secrets base64-encoded AS-IS.

    Never decrypted, so the KEK boundary is never crossed. The row's ``cache_version`` and
    ``updated_at`` are the store's own, made anew on restore, and omitted.
    """
    rows = await RedisPgConnectorTokenStore().list_all_including_expired()
    return [
        {
            **row.facts.model_dump(mode="json"),
            "session_expires_at": _iso(row.session_expires_at),
            "encrypted_blob_b64": base64.b64encode(row.blob).decode("ascii"),
        }
        for row in rows
    ]


def _connection(entry: dict[str, Any]) -> StoredConnection:
    facts = dict(entry)
    blob, session_expires_at = facts.pop("encrypted_blob_b64"), facts.pop("session_expires_at")
    return StoredConnection(
        facts=ConnectionFacts.model_validate(facts),
        blob=base64.b64decode(blob),
        session_expires_at=_when(session_expires_at),
    )


async def import_connector_connections(
    payload: list[dict[str, Any]], mode: Literal["skip", "overwrite"] = "skip"
) -> BackupSectionReport:
    """Write each connection back whole under its original connection id through the token store.

    Keyed by ``connection_id``: ``skip`` leaves an already-present connection untouched,
    ``overwrite`` rewrites it. A claim another connection holds (a ``one`` connector's slot, a
    ``many`` connector's account) is a per-row reported error while the rest restore; any
    other database error aborts the section. The store moves each restored connection's cache
    entry to the restored version after the commit and raises when that write-back fails.
    """
    connections = [_connection(entry) for entry in payload]
    results = await RedisPgConnectorTokenStore().restore(connections, overwrite=mode == "overwrite")

    report = _empty_report()
    for result in results:
        if result.outcome == "skipped_existing":
            report.details["skipped_existing"] += 1
        elif result.outcome == "refused":
            report.errors.append(f"connection {result.connection_id!r}: {result.refusal}")
            report.skipped += 1
        else:
            _count(report, result.outcome == "updated")
    return report


# -- connector_oauth_clients (sealed client credentials, secret) -------------


async def export_connector_oauth_clients() -> list[dict[str, Any]]:
    """Export every stored OAuth client row, ``encrypted_blob`` base64-encoded AS-IS.

    Never decrypted, so the KEK boundary is never crossed. Dead and expired rows are exported
    too: a grant issued under one still names it.
    """
    rows = await client_store.active_client_store().enumerate_rows()
    return [
        {
            "client_row_id": row.client_row_id,
            "connector_id": row.connector_id,
            "issuer": row.issuer,
            "client_id": row.client_id,
            "source": row.source,
            "redirect_uri": row.redirect_uri,
            "secret_expires_at": _iso(row.secret_expires_at),
            "dead": row.dead,
            "encrypted_blob_b64": base64.b64encode(row.encrypted_blob).decode("ascii"),
            "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at),
        }
        for row in rows
    ]


async def import_connector_oauth_clients(
    payload: list[dict[str, Any]], mode: Literal["skip", "overwrite"] = "skip"
) -> BackupSectionReport:
    """Restore each client row whole under its original ``client_row_id`` through the client store.

    A row is matched by its natural key (``connector_id``, ``issuer``, ``client_id``); an imported
    manual row also meets the provider's existing manual row. ``skip`` leaves a matched row
    untouched and reports the imported one as skipped; ``overwrite`` replaces the matched rows with
    the imported one. Any database error aborts the section, which then wrote nothing.
    """
    rows = [
        StoredClientRow(
            client_row_id=entry["client_row_id"],
            connector_id=entry["connector_id"],
            issuer=entry["issuer"],
            client_id=entry["client_id"],
            source=entry["source"],
            redirect_uri=entry.get("redirect_uri"),
            secret_expires_at=_when(entry.get("secret_expires_at")),
            dead=bool(entry["dead"]),
            encrypted_blob=base64.b64decode(entry["encrypted_blob_b64"]),
            created_at=datetime.fromisoformat(entry["created_at"]),
            updated_at=datetime.fromisoformat(entry["updated_at"]),
        )
        for entry in payload
    ]
    results = await client_store.active_client_store().restore(rows, overwrite=mode == "overwrite")

    report = _empty_report()
    for result in results:
        if result.outcome == "skipped_existing":
            report.details["skipped_existing"] += 1
        else:
            _count(report, result.outcome == "replaced")
    return report


def _count(report: BackupSectionReport, existed: bool) -> None:
    """Bump the created/updated tally for one upserted row."""
    if existed:
        report.updated += 1
    else:
        report.created += 1
