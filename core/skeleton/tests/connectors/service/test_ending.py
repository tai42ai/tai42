"""A connector's connections ended by the act that ends the server they were made for."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.steps import ConnectionSteps
from tai42_kit.clients.background_end import wait_for_background_ends
from tai42_kit.time_testing import park_until

from tai42_skeleton.connectors import connection_steps
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service import start_connect
from tai42_skeleton.connectors.service.connection_service.ending import (
    changed_text,
    deleted_text,
    end_connections,
    end_connections_on,
    read_ending,
    settle_ended,
)

from ..conftest import CID, CID2, OWNER, make_form_record, make_oauth_descriptor, make_oauth_record
from .conftest import ORIGIN, install_in_place, recording_order, two_way_descriptor

CID3 = "33333333-3333-4333-8333-333333333333"
CID4 = "44444444-4444-4444-8444-444444444444"
BOB = "user:bob"
CHANGED = "Acme was changed"


def _states(records) -> dict[str, tuple[str, str | None, str | None]]:
    return {cid: (r.state, r.state_text, r.vendor_revocation) for cid, r in records.items()}


async def test_every_connection_of_the_connector_is_ended_and_let_go_of(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    records[CID] = make_oauth_record()
    records[CID2] = make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared")
    records[CID3] = make_form_record(connection_id=CID3, connector_id="acme", owner="user:carol")
    store.lapse(CID3)
    other = make_form_record(connection_id=CID4)
    records[CID4] = other
    order = recording_order(monkeypatch, store)

    ended = await end_connections(await read_ending(make_oauth_descriptor()), changed_text("Acme"), wait=True)

    assert ended == 3
    assert _states(records) == {
        CID: ("revoked", CHANGED, "revoked"),
        CID2: ("revoked", CHANGED, "revoked"),
        CID3: ("revoked", CHANGED, None),
        CID4: ("connected", None, None),
    }
    assert records[CID4] == other
    assert [record.holds_grant for record in records.values()] == [False] * 4
    assert set(store.slots.values()) == {CID4}
    assert not store.lapsed(CID3)
    assert order == [("revoke", "refresh-tok"), ("put", CID), ("revoke", "refresh-tok"), ("put", CID2)]


@pytest.mark.parametrize("in_a_transaction", [False, True])
async def test_an_ended_connection_stands_as_long_as_its_connector_declares(harness, in_a_transaction: bool):
    _, records, store, _, _, _ = harness
    hour = timedelta(hours=1)
    descriptor = make_oauth_descriptor().model_copy(update={"session_ttl": hour})
    install_in_place(descriptor)
    # No grant is held, so letting go writes nothing after the end itself.
    records[CID] = make_form_record(connector_id="acme")
    store.lapse(CID)
    ending = await read_ending(descriptor)
    before = datetime.now(UTC)
    if in_a_transaction:
        async with store.pg.connection() as conn, conn.transaction():
            await end_connections_on(conn, ending, CHANGED)
    else:
        await end_connections(ending, CHANGED, wait=True)
    ends = store.pg.held(CID).session_expires_at
    assert ends is not None
    assert before + hour <= ends <= datetime.now(UTC) + hour


async def test_a_connection_already_revoked_is_not_ended_again(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    held = make_oauth_record(state="revoked").rewritten({"state_text": "before", "vendor_revocation": "failed"})
    records[CID] = held
    order = recording_order(monkeypatch, store)
    assert await end_connections(await read_ending(make_oauth_descriptor()), deleted_text("Acme"), wait=True) == 0
    assert records[CID] == held
    assert order == []


async def test_the_connections_are_let_go_of_by_what_stood_before_the_act(harness):
    _, records, _, _, _, _ = harness
    records[CID] = make_form_record(connector_id="acme")
    let_go: list[str] = []

    async def revoke(connection):
        let_go.append(connection.config_values["api_key"].get_secret_value())

    connection_steps.register_connection_steps("acme", ConnectionSteps(revoke=revoke))
    ending = await read_ending(make_oauth_descriptor())
    connection_steps.reset_registry()
    registry.reset_registry()

    await end_connections(ending, deleted_text("Acme"), wait=True)

    assert let_go == ["k"]
    assert _states(records) == {CID: ("revoked", "Acme does not exist (deleted)", "revoked")}


async def test_an_act_ends_them_in_its_own_transaction_and_waits_for_no_service(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    records[CID] = make_oauth_record()
    await store.get(CID)
    order = recording_order(monkeypatch, store)
    revoke, answering = oauth_client.revoke, asyncio.Event()

    async def slow_revoke(**kwargs):
        await park_until(answering)
        return await revoke(**kwargs)

    monkeypatch.setattr(oauth_client, "revoke", slow_revoke)
    ending = await read_ending(make_oauth_descriptor())

    async with store.pg.connection() as conn, conn.transaction():
        ended = await end_connections_on(conn, ending, CHANGED)
    await settle_ended(ending, ended)

    # Served by no cache at once, its service not answered yet.
    row = await store.get(CID)
    assert (row.facts.state, row.facts.vendor_revocation, row.blob) == ("revoked", None, b"")
    assert order == []
    answering.set()
    await wait_for_background_ends()
    assert order == [("revoke", "refresh-tok"), ("put", CID)]
    assert _states(records) == {CID: ("revoked", CHANGED, "revoked")}


async def test_an_act_rolled_back_ends_nothing(harness):
    _, records, store, _, _, _ = harness
    held = make_oauth_record()
    records[CID] = held
    ending = await read_ending(make_oauth_descriptor())

    async def the_act() -> None:
        async with store.pg.connection() as conn, conn.transaction():
            await end_connections_on(conn, ending, CHANGED)
            raise RuntimeError("the act failed")

    with pytest.raises(RuntimeError, match="the act failed"):
        await the_act()
    assert records[CID] == held


async def test_the_owner_connects_again_at_once_and_the_late_answer_touches_nothing_of_it(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    records[CID] = make_oauth_record()
    recording_order(monkeypatch, store)
    await end_connections(await read_ending(make_oauth_descriptor()), CHANGED)
    made = await start_connect(
        owner=OWNER, connector_id="acme", way="token", fields={"token": "t"}, return_url=None, origin=ORIGIN
    )
    assert isinstance(made, ConnectionRecord)
    await wait_for_background_ends()
    assert store.slots == {("acme", OWNER, "private"): made.connection_id}
    assert records[made.connection_id] == made
    assert _states(records)[CID] == ("revoked", CHANGED, "revoked")


async def test_an_answer_that_comes_after_the_connection_was_remade_is_not_written(harness, monkeypatch):
    _, records, _, _, _, _ = harness
    records[CID] = make_oauth_record()

    async def remade_meanwhile(*, descriptor, resolved, client, token):
        records[CID] = make_oauth_record()
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", remade_meanwhile)
    await end_connections(await read_ending(make_oauth_descriptor()), CHANGED, wait=True)
    assert _states(records) == {CID: ("connected", None, None)}


async def test_one_that_fails_to_be_let_go_of_stops_no_other(harness, monkeypatch, caplog):
    _, records, store, _, _, _ = harness
    records[CID] = make_oauth_record()
    records[CID2] = make_oauth_record(connection_id=CID2, owner=BOB)
    store.blobs[CID] = b"sealed by a key that is gone"
    order = recording_order(monkeypatch, store)
    with caplog.at_level(logging.WARNING):
        assert await end_connections(await read_ending(make_oauth_descriptor()), CHANGED, wait=True) == 2
    assert _states(records) == {CID: ("revoked", CHANGED, "failed"), CID2: ("revoked", CHANGED, "revoked")}
    assert order == [("put", CID), ("revoke", "refresh-tok"), ("put", CID2)]
    assert CID in caplog.text
