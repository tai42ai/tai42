"""The listing asked for by itself: the entries of a connection listed and bound again, nothing of it changed."""

from __future__ import annotations

import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError

from tai42_skeleton.app.bus.ops import BindListedMcps
from tai42_skeleton.connectors.runtime import resolver
from tai42_skeleton.connectors.service.connection_service import list_tools_again

from ..conftest import CID, OWNER, make_oauth_record

BOB = "user:bob"


@pytest.fixture(autouse=True)
def _the_resolver_s_store(harness, monkeypatch) -> None:
    _, _, store, _, _, _ = harness
    monkeypatch.setattr(resolver, "token_store", lambda: store)


@pytest.mark.parametrize(("visibility", "principal"), [("private", OWNER), ("shared", BOB)], ids=["own", "shared"])
async def test_the_enabled_entries_are_listed_with_the_connection_and_bound(harness, visibility, principal):
    _, records, _, _, events, _ = harness
    held = make_oauth_record(enabled_sub_services=["cal", "mail"], visibility=visibility)
    records[CID] = held

    await list_tools_again(CID, principal)

    titles = ["acme_cal", "acme_mail"]
    assert events["listings"] == [(titles, CID, principal)]
    assert [b["op"] for b in events["broadcasts"]] == [BindListedMcps(op="bind_listed_mcps", titles=titles)]
    assert records[CID] == held


@pytest.mark.parametrize(
    ("held", "principal"),
    [(make_oauth_record(), BOB), (make_oauth_record(state="revoked"), OWNER), (None, OWNER)],
    ids=["another-person-s", "revoked", "gone"],
)
async def test_a_connection_the_principal_cannot_use_lists_nothing(harness, held, principal):
    _, records, _, _, events, _ = harness
    if held is not None:
        records[CID] = held
    with pytest.raises(ConnectionRefusedByResolverError):
        await list_tools_again(CID, principal)
    assert events["listings"] == []
