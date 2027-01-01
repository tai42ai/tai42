"""A keep-alive never costs another writer its write: a reconnect completion and a sub-service update that
loaded the record before a keep-alive put still commit after it (no ConcurrentConnectionUpdateError)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.connectors.service import FlowOperation

import tai42_skeleton.connectors.runtime.refresh as refresh_mod
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.service.connection_service import making, patch
from tai42_skeleton.connectors.service.connection_service.complete import complete_connect
from tai42_skeleton.connectors.service.connection_service.patch import patch_sub_services
from tai42_skeleton.connectors.store.persistence import load_record_with_blob, sealed_connection

from ..conftest import CID, make_oauth_record
from .conftest import ORIGIN, _flow, _token_response

pytestmark = pytest.mark.usefixtures("fresh_refresh_owner")


def _share_the_store_with_the_resolver(harness, monkeypatch) -> None:
    """Point the resolver at the harness's records and compare-and-set store, the connection's life half over."""
    records, store, _, _, _ = harness
    store.blobs[CID] = sealed_connection(records[CID]).blob

    async def _load(connection_id, *, durable=False):
        ends = datetime.now(UTC) + timedelta(days=90)
        stored = replace(sealed_connection(records[connection_id]), session_expires_at=ends)
        return records[connection_id], replace(stored, blob=store.blobs[connection_id])

    @asynccontextmanager
    async def _lock(connection_id):
        yield

    async def _none(cid):
        return None

    monkeypatch.setattr(refresh_mod, "load_as_stored", _load)
    monkeypatch.setattr(refresh_mod, "connection_lock", _lock)
    monkeypatch.setattr(refresh_mod, "token_store", lambda: store)
    monkeypatch.setattr(making, "clear_refresh_cooldown", _none)

    original_load = load_record_with_blob

    async def _load_then_a_peer_keeps_alive(cid, **kwargs):
        loaded = await original_load(cid, **kwargs)
        # Between this writer's load and its write-back, another caller serves the record.
        before = store.blobs[cid]
        await refresh_mod.serve_record(cid)
        assert store.blobs[cid] == before  # the keep-alive put the same ciphertext back
        return loaded

    for module in (making, patch):
        monkeypatch.setattr(module, "load_record_with_blob", _load_then_a_peer_keeps_alive)


async def test_a_reconnect_that_loaded_before_a_keep_alive_still_commits(harness, monkeypatch):
    records, store, flows, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID, enabled_sub_services=["mail"])
    _share_the_store_with_the_resolver(harness, monkeypatch)
    puts_before = len(store.puts)
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flows[flow.flow_id] = flow

    async def _exchange(**kwargs):
        return _token_response(access_token="reconnected-at")

    monkeypatch.setattr(oauth_client, "exchange_code", _exchange)
    await complete_connect(flow_id=flow.flow_id, code="c")
    # The keep-alive and the reconnect's write both committed.
    assert len(store.puts) == puts_before + 2


async def test_a_sub_service_update_that_loaded_before_a_keep_alive_still_commits(harness, monkeypatch):
    records, store, _, _, _ = harness
    records[CID] = make_oauth_record(
        connection_id=CID, enabled_sub_services=["mail", "cal"], granted_scopes=["mail.read", "mail.send", "cal.read"]
    )
    _share_the_store_with_the_resolver(harness, monkeypatch)
    puts_before = len(store.puts)
    result = await patch_sub_services(connection_id=CID, desired=["mail"], return_url="/x", origin=ORIGIN)
    assert result.enabled_sub_services == ["mail"]
    assert len(store.puts) == puts_before + 2
