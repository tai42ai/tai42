"""The share and the unshare of a connection, its connector installed and gone.

A share of one already shared and an unshare of one already private change nothing and are
answered unchanged.
"""

from __future__ import annotations

import pytest
from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.connectors.service import ConnectionConflictError

from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service import write_sharing

from ..conftest import CID, CID2, make_form_record, make_form_stdio_descriptor, make_oauth_record
from .conftest import hold_the_private_slot, hold_the_shared_slot, install_in_place, recording_order

_SHARED = {"visibility": "shared", "shared_with": "*"}
_PRIVATE = {"visibility": "private", "shared_with": None}


async def test_a_share_of_a_connection_no_installed_item_ships_is_out_of_reach_and_writes_nothing(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    held = make_oauth_record(connection_id=CID)
    hold_the_private_slot(store, records, held)
    registry.reset_registry()
    order = recording_order(monkeypatch, store)
    with pytest.raises(ConnectorOutOfReachError, match=r"^connector acme is not yours or does not exist$"):
        await write_sharing(held.rewritten(_SHARED))
    assert order == []
    assert records[CID] == held


async def test_an_unshare_of_a_connection_no_installed_item_ships_is_written(harness):
    _, records, store, _, _, _ = harness
    held = make_oauth_record(connection_id=CID, visibility="shared")
    hold_the_shared_slot(store, records, held)
    registry.reset_registry()
    await write_sharing(held.rewritten(_PRIVATE))
    assert (records[CID].visibility, records[CID].shared_with) == ("private", None)


async def test_an_unshare_beside_the_owner_s_private_one_is_refused_in_the_record_s_words_with_the_connector_gone(
    harness,
):
    _, records, store, _, _, _ = harness
    held = make_oauth_record(connection_id=CID, visibility="shared")
    hold_the_shared_slot(store, records, held)
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID2))
    registry.reset_registry()
    with pytest.raises(
        ConnectionConflictError, match=r"^you already have a connection for Acme: disconnect one of them$"
    ):
        await write_sharing(held.rewritten(_PRIVATE))
    assert records[CID] == held


async def test_a_share_on_a_many_connector_replaces_nothing(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    install_in_place(make_form_stdio_descriptor(), cardinality="many")
    records[CID2] = make_form_record(connection_id=CID2, owner="user:bob", visibility="shared", single=None)
    held = make_form_record(connection_id=CID, single=None)
    records[CID] = held
    order = recording_order(monkeypatch, store)
    await write_sharing(held.rewritten(_SHARED))
    assert order == [("put", CID)]
    assert records[CID].shared
    assert records[CID2].shared


@pytest.mark.parametrize(
    ("held_as", "written_as"),
    [("shared", _SHARED), ("private", _PRIVATE)],
    ids=["share-of-the-shared", "unshare-of-the-private"],
)
async def test_a_sharing_that_changes_nothing_is_answered_unchanged_with_the_connector_gone(
    harness, monkeypatch, held_as, written_as
):
    _, records, store, _, _, _ = harness
    held = make_oauth_record(connection_id=CID, visibility=held_as)
    hold = hold_the_shared_slot if held_as == "shared" else hold_the_private_slot
    hold(store, records, held)
    registry.reset_registry()
    order = recording_order(monkeypatch, store)
    await write_sharing(held.rewritten(written_as))
    assert order == []
    assert records[CID] == held
