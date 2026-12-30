"""Full-table re-encrypt sweep: rewrite every sealed blob under the current KEK.

Rewriting under the current ``CONNECTORS_KEK`` lets a KEK rotation converge so the previous
key can retire. Three tables hold sealed blobs and all are swept, each through its own store:
the connection token records, the stored OAuth client credentials and the secret variables.

Enumeration reads each store's full durable listing, covering EVERY row, a lapsed session, a dead
client and an expired one included, so retiring the old key leaves no blob unreadable. A blob still
under a previous ring key is re-encrypted under the current key and written back alone, whatever
else its row holds left as it stands, through the store's compare-and-set, so a concurrent writer is
never clobbered. A miss re-reads and retries a bounded number of times: the peer's write is already
under the current key, so the re-read usually converges. A blob no ring key can open is counted and
named, never swallowed; a missing or malformed KEK is a deployment fault for every row and propagates.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Literal

from tai42_contract.connectors.store import StoredConnection

from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.client_store import ConnectorClientStore, StoredClientRow, client_aad
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.variables import store as variable_store
from tai42_skeleton.variables.store import SealedValue

logger = logging.getLogger(__name__)

# Bounded per-row retries when a compare-and-set loses to a concurrent refresh.
_MAX_CAS_RETRIES = 3

_Outcome = Literal["reencrypted", "skipped", "failed"]


async def reencrypt_connection_tokens() -> dict[str, Any]:
    """Re-encrypt every connector token blob, client credential blob and secret variable under the current KEK.

    Returns a count report ``{scanned, reencrypted, skipped, failed, failed_connection_ids,
    clients_scanned, clients_reencrypted, clients_skipped, clients_failed, failed_client_row_ids,
    variables_scanned, variables_reencrypted, variables_skipped, variables_failed,
    failed_variable_names, cas_retries}`` (``cas_retries`` counts all three tables). Idempotent: a
    blob already under the current key is skipped. A missing/malformed ``CONNECTORS_KEK``
    raises for every row, so it propagates rather than being logged as a per-blob failure.
    """
    store = RedisPgConnectorTokenStore()
    connections = await _sweep(
        "connection(s)",
        await store.list_all_including_expired(),
        lambda row: row.facts.connection_id,
        partial(_converge_connection, store),
    )
    clients_store = client_store.active_client_store()
    clients = await _sweep(
        "client row(s)",
        await clients_store.enumerate_rows(),
        lambda row: row.client_row_id,
        partial(_converge_client_row, clients_store),
    )
    variables = await _sweep(
        "variable(s)", await variable_store.list_sealed_values(), lambda variable: variable.name, _converge_variable
    )
    return {
        "scanned": connections.scanned,
        "reencrypted": connections.reencrypted,
        "skipped": connections.skipped,
        "failed": len(connections.failed),
        "failed_connection_ids": connections.failed,
        "clients_scanned": clients.scanned,
        "clients_reencrypted": clients.reencrypted,
        "clients_skipped": clients.skipped,
        "clients_failed": len(clients.failed),
        "failed_client_row_ids": clients.failed,
        "variables_scanned": variables.scanned,
        "variables_reencrypted": variables.reencrypted,
        "variables_skipped": variables.skipped,
        "variables_failed": len(variables.failed),
        "failed_variable_names": variables.failed,
        "cas_retries": connections.cas_retries + clients.cas_retries + variables.cas_retries,
    }


@dataclass
class _Sweep:
    """One table's counts; ``failed`` names each row that did not converge."""

    scanned: int = 0
    reencrypted: int = 0
    skipped: int = 0
    cas_retries: int = 0
    failed: list[str] = field(default_factory=list)


async def _sweep[Row](
    noun: str,
    rows: Sequence[Row],
    name_of: Callable[[Row], str],
    converge: Callable[[Row], Awaitable[tuple[_Outcome, int]]],
) -> _Sweep:
    """Bring each of one table's rows under the current key through ``converge``, counting the outcomes."""
    sweep = _Sweep(scanned=len(rows))
    for row in rows:
        outcome, retries = await converge(row)
        sweep.cas_retries += retries
        if outcome == "reencrypted":
            sweep.reencrypted += 1
        elif outcome == "skipped":
            sweep.skipped += 1
        else:
            sweep.failed.append(name_of(row))
    if sweep.failed:
        logger.error("connectors: re-encrypt sweep could not converge %d %s: %s", len(sweep.failed), noun, sweep.failed)
    return sweep


async def _converge_variable(variable: SealedValue) -> tuple[_Outcome, int]:
    name = variable.name

    async def reread() -> bytes | None:
        now = (await variable_store.read_variables([name])).get(name)
        return None if now is None else now.sealed_value

    async def rewrite(new: bytes, expected: bytes) -> bool:
        return await variable_store.rewrite_sealed_value(name, new, expected=expected)

    return await _converge(f"variable {name}", variable.sealed_value, name, reread, rewrite)


async def _converge_client_row(store: ConnectorClientStore, row: StoredClientRow) -> tuple[_Outcome, int]:
    async def reread() -> bytes | None:
        now = await store.get_row(row.client_row_id)
        return None if now is None else now.encrypted_blob

    async def rewrite(new: bytes, expected: bytes) -> bool:
        return await store.rewrite_blob(row.client_row_id, new, expected_blob=expected)

    return await _converge(
        f"client row {row.client_row_id}", row.encrypted_blob, client_aad(row.client_row_id), reread, rewrite
    )


async def _converge_connection(store: RedisPgConnectorTokenStore, connection: StoredConnection) -> tuple[_Outcome, int]:
    """:func:`_converge` for one connection, each write under the connection's lock.

    A refresh writes back against the blob it began with, under that lock: a rewrite in between
    would cost it the new tokens.
    """
    connection_id = connection.facts.connection_id

    async def reread() -> bytes | None:
        nonlocal connection
        now = await store.get(connection_id, include_expired=True, durable=True)
        if now is None:
            return None
        connection = now
        return now.blob

    async def rewrite(new: bytes, _expected: bytes) -> bool:
        async with connection_lock(connection_id):
            return await store.rewrite_blob(connection, new)

    return await _converge(f"connection {connection_id}", connection.blob, connection_id, reread, rewrite)


async def _converge(
    name: str,
    blob: bytes | None,
    aad: str,
    reread: Callable[[], Awaitable[bytes | None]],
    rewrite: Callable[[bytes, bytes], Awaitable[bool]],
) -> tuple[_Outcome, int]:
    """Bring one blob under the current key via a bounded compare-and-set loop: the outcome, and the retries it took.

    ``rewrite(new, expected)`` is the store's compare-and-set, ``reread`` the blob as it stands,
    ``None`` where its row is gone or holds none. A missing/malformed KEK propagates.
    """
    retries = 0
    for _ in range(_MAX_CAS_RETRIES + 1):
        if not blob:
            # An ended connection or a moved variable, emptied of its secrets.
            return "skipped", retries
        try:
            plaintext, under_current = crypto.decrypt_reporting_key(blob, aad=aad)
        except crypto.ConnectorEncryptionConfigError:
            raise
        except (crypto.ConnectorBlobUnreadableError, ValueError, TypeError):
            logger.warning("connectors: re-encrypt sweep cannot decrypt %s", name, exc_info=True)
            return "failed", retries
        if under_current:
            return "skipped", retries
        if await rewrite(crypto.encrypt(plaintext, aad=aad), blob):
            return "reencrypted", retries
        retries += 1
        now = await reread()
        if now is None:
            return "skipped", retries
        blob = now
    logger.error("connectors: re-encrypt sweep exhausted CAS retries for %s", name)
    return "failed", retries
