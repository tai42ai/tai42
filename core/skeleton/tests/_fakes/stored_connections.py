"""The connections the operations read, stood in for: each record's facts as the store answers them, no secret."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import pytest
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import StoredConnection

import tai42_skeleton.operations.connections as conn_ops
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError


def stored(record: ConnectionRecord) -> StoredConnection:
    """``record`` as a read answers it; its blob opens nothing."""
    return StoredConnection(facts=record.facts(), blob=b"sealed", session_expires_at=None)


def hold_connections(
    monkeypatch: pytest.MonkeyPatch, *records: ConnectionRecord, lapsed: bool = False
) -> list[tuple[str, bool]]:
    """Make the operations read ``records``; the reads made, each the id and whether a lapsed one was asked for.

    ``lapsed``: every one of them reads as absent but to a read that asks for a lapsed one.
    """
    reads: list[tuple[str, bool]] = []

    async def _load(connection_id: str, *, include_expired: bool = False, durable: bool = False) -> StoredConnection:
        reads.append((connection_id, include_expired))
        for record in records:
            if record.connection_id == connection_id and (include_expired or not lapsed):
                return stored(record)
        raise ConnectionNotFoundError(connection_id)

    async def _live() -> list[StoredConnection]:
        return [] if lapsed else [stored(record) for record in records]

    live: Callable[[], Awaitable[list[StoredConnection]]] = _live
    monkeypatch.setattr(conn_ops, "load_connection", _load)
    monkeypatch.setattr(conn_ops, "token_store", lambda: SimpleNamespace(live_connections=live))
    return reads
