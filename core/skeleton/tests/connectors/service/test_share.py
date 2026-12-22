"""The share and the unshare of a connection whose connector no installed item ships.

Each is refused with the not-installed text and writes nothing; a share of one already shared and
an unshare of one already private change nothing and are answered unchanged.
"""

from __future__ import annotations

import pytest

from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service import write_sharing

from ..conftest import CID, make_oauth_record
from .conftest import hold_the_private_slot, hold_the_shared_slot, recording_order

_SHARED = {"visibility": "shared", "shared_with": "*"}
_PRIVATE = {"visibility": "private", "shared_with": None}


@pytest.mark.parametrize(
    ("held_as", "written_as"),
    [("private", _SHARED), ("shared", _PRIVATE)],
    ids=["share", "unshare"],
)
async def test_a_sharing_change_of_a_connection_no_installed_item_ships_is_refused_and_writes_nothing(
    harness, monkeypatch, held_as, written_as
):
    _, records, store, _, _, _ = harness
    held = make_oauth_record(connection_id=CID, visibility=held_as)
    hold = hold_the_shared_slot if held_as == "shared" else hold_the_private_slot
    hold(store, records, held)
    registry.reset_registry()
    order = recording_order(monkeypatch, store)
    with pytest.raises(ValueError, match=r"^connector acme is not installed$"):
        await write_sharing(held.rewritten(written_as))
    assert order == []
    assert records[CID] == held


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
