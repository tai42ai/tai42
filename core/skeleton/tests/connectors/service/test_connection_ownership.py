"""The connection kind's ownership registration: listed from every durable row, its owner rewritten in place."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionRecord
from tai42_contract.ownership import OwnerRewrite, RecordOutOfReachError

from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.service.connection_service import ownership as ownership_mod
from tai42_skeleton.connectors.service.connection_service.ownership import connection_registration
from tai42_skeleton.connectors.store.redis_pg import StoredConnection

from ..conftest import CID, CID2, OWNER, make_form_record, make_oauth_record

CID3 = "33333333-3333-4333-8333-333333333333"
BOB = "user:bob"
MOVED_AT = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _store_row(store, records, record: ConnectionRecord, *, lapsed: bool = False) -> None:
    """Store ``record`` as its encrypted durable row, its session lapsed where asked."""
    records[record.connection_id] = record
    store.blobs[record.connection_id] = crypto.encrypt(
        record.to_storage_json().encode("utf-8"), aad=record.connection_id
    )
    if lapsed:
        store.expired.add(record.connection_id)


@pytest.fixture
def durable_rows(harness, monkeypatch):
    """Answer the store's every-durable-row listing from the harness store's blobs, lapsed rows included."""
    _, records, store, _, _, _ = harness

    class _Rows:
        async def list_all_including_expired(self) -> list[StoredConnection]:
            return [
                StoredConnection(
                    connection_id=connection_id,
                    slot=ownership_mod.slot_of(records[connection_id]),
                    encrypted_blob=blob,
                    session_expires_at=None,
                )
                for connection_id, blob in sorted(store.blobs.items())
            ]

    monkeypatch.setattr(ownership_mod, "RedisPgConnectorTokenStore", _Rows)
    return records, store


def _slots_written(monkeypatch, store) -> list:
    written: list = []
    real_put = store.put

    async def put(connection_id, blob, **kwargs):
        written.append(kwargs.get("slot"))
        return await real_put(connection_id, blob, **kwargs)

    monkeypatch.setattr(store, "put", put)
    return written


async def test_the_listing_by_owner_answers_every_connection_of_theirs_a_lapsed_one_among_them(durable_rows):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID))
    _store_row(store, records, make_form_record(connection_id=CID2), lapsed=True)
    _store_row(store, records, make_oauth_record(connection_id=CID3, owner=BOB))

    rows = await connection_registration().list_by_owner(OWNER)

    assert sorted(row.name for row in rows) == [CID, CID2]
    assert {(row.owner, row.enabled) for row in rows} == {(OWNER, True)}


async def test_the_owner_rewrite_moves_the_owner_and_keeps_the_sharing_and_the_state(durable_rows, monkeypatch):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID, visibility="shared"))
    written = _slots_written(monkeypatch, store)

    await connection_registration().rewrite_owner(
        OwnerRewrite(name=CID, owner="root", transferred_by="admin", transferred_at=MOVED_AT)
    )

    moved = records[CID]
    assert (moved.owner, moved.transferred_by, moved.transferred_at) == ("root", "admin", MOVED_AT)
    assert (moved.visibility, moved.shared_with, moved.state, moved.vendor_revocation) == (
        "shared",
        "*",
        "connected",
        None,
    )
    assert moved.access_token is not None
    assert moved.access_token.get_secret_value() == "access-tok"
    assert [(slot.owner, slot.visibility) for slot in written] == [("root", "shared")]


async def test_a_rewrite_of_a_connection_changed_since_its_read_is_out_of_reach_and_writes_nothing(
    durable_rows, monkeypatch
):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID))
    real_read_all = ownership_mod._read_all

    async def read_then_change() -> list[tuple[str, ConnectionRecord]]:
        as_read = await real_read_all()
        _store_row(store, records, make_oauth_record(connection_id=CID, state="expired"))
        return as_read

    monkeypatch.setattr(ownership_mod, "_read_all", read_then_change)
    stale = connection_registration()
    written = _slots_written(monkeypatch, store)

    with pytest.raises(RecordOutOfReachError):
        await stale.rewrite_owner(OwnerRewrite(name=CID, owner="root", transferred_by="admin", transferred_at=MOVED_AT))
    assert written == []
    assert records[CID].owner == OWNER


async def test_a_rewrite_of_a_connection_gone_since_its_read_is_out_of_reach(durable_rows, monkeypatch):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID))
    real_read_all = ownership_mod._read_all

    async def read_then_remove() -> list[tuple[str, ConnectionRecord]]:
        as_read = await real_read_all()
        await store.delete(CID)
        return as_read

    monkeypatch.setattr(ownership_mod, "_read_all", read_then_remove)

    with pytest.raises(RecordOutOfReachError):
        await connection_registration().rewrite_owner(
            OwnerRewrite(name=CID, owner="root", transferred_by="admin", transferred_at=MOVED_AT)
        )


async def test_a_rewrite_of_an_id_no_connection_holds_is_out_of_reach(durable_rows):
    with pytest.raises(RecordOutOfReachError):
        await connection_registration().rewrite_owner(
            OwnerRewrite(name=CID, owner="root", transferred_by="admin", transferred_at=MOVED_AT)
        )


async def test_an_unreadable_row_fails_the_listing_and_is_never_skipped(durable_rows):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID))
    store.blobs[CID] = b"not-a-sealed-record"

    with pytest.raises(Exception):  # noqa: B017, PT011 — any decrypt failure: the point is that it raises
        await connection_registration().list_by_owner(OWNER)


def test_the_connection_kind_registers_with_no_removal_with_its_owner():
    registration = connection_registration()

    assert registration.kind is CONNECTION_KIND
    assert registration.remove_with_owner is None
