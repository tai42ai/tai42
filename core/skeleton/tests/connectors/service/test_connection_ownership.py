"""The connection kind's ownership registration: listed from every durable row, its owner rewritten in place."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionRecord
from tai42_contract.ownership import OwnerRewrite, RecordOutOfReachError

from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service.ownership import connection_label, connection_registration

from ..conftest import CID, CID2, OWNER, make_form_record, make_oauth_record

CID3 = "33333333-3333-4333-8333-333333333333"
BOB = "user:bob"
MOVED_AT = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
MOVE = OwnerRewrite(name=CID, owner="root", transferred_by="admin", transferred_at=MOVED_AT)


def _store_row(store, records, record: ConnectionRecord, *, lapsed: bool = False) -> None:
    """Store ``record`` as its durable row, its session lapsed where asked."""
    records[record.connection_id] = record
    if lapsed:
        store.lapse(record.connection_id)


@pytest.fixture
def durable_rows(harness):
    """The records and the store the registration reads its rows of."""
    _, records, store, _, _, _ = harness
    return records, store


async def test_the_listing_by_owner_answers_every_connection_of_theirs_a_lapsed_one_among_them(durable_rows):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID))
    _store_row(store, records, make_form_record(connection_id=CID2), lapsed=True)
    _store_row(store, records, make_oauth_record(connection_id=CID3, owner=BOB))

    rows = await connection_registration().list_by_owner(OWNER)

    assert sorted(row.name for row in rows) == [CID, CID2]
    assert {(row.owner, row.enabled) for row in rows} == {(OWNER, True)}


async def test_the_owner_rewrite_moves_the_owner_and_keeps_the_sharing_and_the_state(durable_rows):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID, visibility="shared"))

    await connection_registration().rewrite_owner(MOVE, records[CID].facts())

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
    assert store.slots == {("acme", None, "shared"): CID}


async def test_a_rewrite_keeps_what_a_token_refresh_wrote_since_the_record_was_read(durable_rows):
    records, store = durable_rows
    as_read = make_oauth_record(connection_id=CID)
    expires_at = MOVED_AT + timedelta(hours=1)
    refreshed = as_read.rewritten({"access_token": "refreshed-tok", "access_token_expires_at": expires_at})
    _store_row(store, records, refreshed)

    await connection_registration().rewrite_owner(MOVE, as_read.facts())

    moved = records[CID]
    assert (moved.owner, moved.transferred_by, moved.access_token_expires_at) == ("root", "admin", expires_at)
    assert moved.access_token.get_secret_value() == "refreshed-tok"


async def test_a_rewrite_of_a_connection_whose_ownership_changed_since_its_read_is_out_of_reach_and_writes_nothing(
    durable_rows,
):
    records, store = durable_rows
    as_read = make_oauth_record(connection_id=CID).facts()
    _store_row(store, records, make_oauth_record(connection_id=CID, owner=BOB))

    with pytest.raises(RecordOutOfReachError):
        await connection_registration().rewrite_owner(MOVE, as_read)
    assert store.puts == []
    assert records[CID].owner == BOB


async def test_a_rewrite_of_a_connection_gone_since_its_read_is_out_of_reach(durable_rows):
    with pytest.raises(RecordOutOfReachError):
        await connection_registration().rewrite_owner(MOVE, make_oauth_record(connection_id=CID).facts())


async def test_a_connection_whose_secrets_cannot_be_opened_is_listed_like_the_others(durable_rows):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID))
    store.blobs[CID] = b"not-a-sealed-record"

    assert [row.name for row in await connection_registration().list_by_owner(OWNER)] == [CID]


@pytest.mark.parametrize("visibility", ["private", "shared"])
async def test_a_connection_whose_service_is_not_installed_is_listed_like_the_others(durable_rows, visibility):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID, visibility=visibility))
    registry.reset_registry()

    (row,) = await connection_registration().list_by_owner(OWNER)

    assert row.name == CID


async def test_a_shared_connection_of_an_uninstalled_service_passes_to_another_owner(durable_rows):
    records, store = durable_rows
    _store_row(store, records, make_oauth_record(connection_id=CID, visibility="shared"))
    registry.reset_registry()

    await connection_registration().rewrite_owner(MOVE, records[CID].facts())

    assert (records[CID].owner, records[CID].shared) == ("root", True)


@pytest.mark.parametrize(
    ("account", "label"), [("user@acme.test", "Acme · user@acme.test"), (None, "Acme")], ids=["named", "unnamed"]
)
def test_a_connection_is_labelled_by_its_service_and_its_account_where_it_has_one(account, label):
    assert connection_label(make_oauth_record().rewritten({"account_identity": account})) == label


def test_the_connection_kind_registers_with_no_removal_with_its_owner():
    registration = connection_registration()

    assert registration.kind is CONNECTION_KIND
    assert registration.remove_with_owner is None
