"""A reconnect that leaves a sign-in's grant for a way of another kind: its write, the revoke, the answer kept."""

from __future__ import annotations

import logging

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.providers import ConnectorCardinality, ConnectorWay, WayCredential
from tai42_contract.connectors.service import ConnectionConflictError, StartConnectResult
from tai42_contract.connectors.steps import Account, AfterConnectStep, ConnectionSteps, ExternalCredential

from tai42_skeleton.connectors.connection_steps import register_connection_steps
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.service.connection_service.complete import complete_connect
from tai42_skeleton.connectors.service.connection_service.ending import end_connections, read_ending
from tai42_skeleton.connectors.service.connection_service.start import start_reconnect

from ..conftest import CID, CID2, OWNER, make_oauth_record
from .conftest import ORIGIN, install_in_place, recording_order, two_way_descriptor

BOB = "user:bob"
KINDS = {"token": "form", "page": "external"}

pytestmark = pytest.mark.usefixtures("mounted")


@pytest.fixture(params=list(KINDS))
def way(request) -> str:
    """The way the connection is reconnected under."""
    return request.param


def _install(*, cardinality: ConnectorCardinality = "one", after_connect: AfterConnectStep | None = None) -> None:
    """``acme`` with a ``form`` and an ``external`` way beside its sign-in, each naming the account ``acct``."""
    descriptor = two_way_descriptor()
    page = ConnectorWay(id="page", label="Page", page="/connect", credential=WayCredential(kind="external"))
    install_in_place(descriptor.model_copy(update={"ways": [*descriptor.ways, page]}), cardinality=cardinality)

    async def verify(way, fields):
        return Account(identity="acct")

    async def exchange(code, extras, values, account):
        return ExternalCredential(access_token=SecretStr("at"), account=Account(identity="acct"))

    register_connection_steps("acme", ConnectionSteps(verify=verify, exchange=exchange, after_connect=after_connect))


async def _reconnect_under(way: str) -> None:
    started = await start_reconnect(
        connection_id=CID, way=way, fields={"token": "t"} if way == "token" else {}, return_url="/c", origin=ORIGIN
    )
    if isinstance(started, StartConnectResult):
        await complete_connect(flow_id=started.flow_id, code="c")


@pytest.mark.parametrize("cardinality", ["one", "many"])
async def test_a_refused_reconnect_leaves_the_grant_it_holds_unrevoked(harness, monkeypatch, way, cardinality):
    """Another connection takes the owner's private slot, or the account, while the reconnect runs."""
    records, store, _, _, _ = harness
    if cardinality == "one":
        rival = make_oauth_record(connection_id=CID2)
        held = make_oauth_record(single=False)
    else:
        rival = make_oauth_record(connection_id=CID2, owner=BOB, single=None).rewritten({"account_identity": "acct"})
        held = make_oauth_record(single=None).rewritten({"account_identity": None})

    async def after_connect(connection):
        records[CID2] = rival

    _install(cardinality=cardinality, after_connect=after_connect)
    records[CID] = held
    order = recording_order(monkeypatch, store)
    with pytest.raises(ConnectionConflictError):
        await _reconnect_under(way)
    assert order == [("put", CID)]
    assert records[CID] == held


async def test_the_new_credential_stands_with_no_answer_until_the_vendor_has_given_one(harness, monkeypatch, way):
    records, store, _, _, _ = harness
    _install()
    records[CID] = make_oauth_record().rewritten({"vendor_revocation": "failed"})
    order = recording_order(monkeypatch, store)
    revoke, during = oauth_client.revoke, []

    async def reading_the_record(**kwargs):
        during.append((records[CID].kind, records[CID].state, records[CID].vendor_revocation))
        return await revoke(**kwargs)

    monkeypatch.setattr(oauth_client, "revoke", reading_the_record)
    await _reconnect_under(way)
    assert during == [(KINDS[way], "connected", None)]
    assert order == [("put", CID), ("revoke", "refresh-tok"), ("put", CID)]
    assert (records[CID].kind, records[CID].vendor_revocation) == (KINDS[way], "revoked")


async def test_a_reconnect_stopped_at_the_vendor_leaves_the_new_credential(harness, monkeypatch, way):
    records, _, _, _, _ = harness
    _install()
    records[CID] = make_oauth_record()

    async def stopped(**kwargs):
        raise RuntimeError("the worker stops")

    monkeypatch.setattr(oauth_client, "revoke", stopped)
    with pytest.raises(RuntimeError, match="the worker stops"):
        await _reconnect_under(way)
    assert (records[CID].kind, records[CID].state, records[CID].vendor_revocation) == (KINDS[way], "connected", None)


async def test_a_connection_ended_while_the_vendor_is_asked_stays_as_the_ending_wrote_it(
    harness, monkeypatch, caplog, way
):
    records, store, _, _, _ = harness
    _install()
    records[CID] = make_oauth_record(owner=OWNER)
    ended = []

    async def ended_meanwhile(**kwargs):
        await end_connections(await read_ending(two_way_descriptor()), "Acme was changed", wait=True)
        ended.append(store.pg.held(CID))
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", ended_meanwhile)
    with caplog.at_level(logging.WARNING):
        await _reconnect_under(way)
    assert [store.pg.held(CID)] == ended
    record = records[CID]
    assert (record.state, record.state_text, record.vendor_revocation) == ("revoked", "Acme was changed", None)
    assert f"the vendor's answer revoked of the grant connection {CID} left is not written" in caplog.text


async def test_a_connection_gone_while_the_vendor_is_asked_is_not_written_back(harness, monkeypatch, way):
    records, _, _, _, _ = harness
    _install()
    records[CID] = make_oauth_record()

    async def gone_meanwhile(**kwargs):
        del records[CID]
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", gone_meanwhile)
    await _reconnect_under(way)
    assert dict(records) == {}
