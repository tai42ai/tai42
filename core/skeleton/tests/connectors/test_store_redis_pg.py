"""RedisPgConnectorTokenStore: its reads, its writes and their claims, the cache beside them, the ending and the
restore."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg.errors import UniqueViolation
from tai42_contract.connectors.errors import ConnectorError, MalformedConnectionIdError
from tai42_contract.connectors.models import ConnectionGrant
from tai42_contract.connectors.store import (
    ConnectionAccountTakenError,
    ConnectionSlot,
    ConnectionSlotTakenError,
    SlotHolder,
)

from tai42_skeleton.connectors.store import token_store
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore, RestoreRowResult

from ._connections_pg import FakePg, FlakyRedis, stored, wire_store
from .conftest import CID, CID2

CID3 = "33333333-3333-4333-8333-333333333333"
PRIVATE = ConnectionSlot(connector_id="acme", owner="user:alice", visibility="private")
SHARED = ConnectionSlot(connector_id="acme", owner="user:alice", visibility="shared")


def _past() -> datetime:
    return datetime.now(UTC) - timedelta(hours=1)


def _future() -> datetime:
    return datetime.now(UTC) + timedelta(hours=1)


@pytest.fixture
def backends(monkeypatch: pytest.MonkeyPatch) -> tuple[FlakyRedis, FakePg]:
    return wire_store(monkeypatch)


@pytest.fixture
def redis(backends: tuple[FlakyRedis, FakePg]) -> FlakyRedis:
    return backends[0]


@pytest.fixture
def pg(backends: tuple[FlakyRedis, FakePg]) -> FakePg:
    return backends[1]


@pytest.fixture
def store(backends: tuple[FlakyRedis, FakePg]) -> RedisPgConnectorTokenStore:
    return RedisPgConnectorTokenStore()


def test_the_accessor_builds_the_store() -> None:
    assert isinstance(token_store(), RedisPgConnectorTokenStore)


# -- get ---------------------------------------------------------------------


async def test_every_fact_is_kept_beside_the_blob(store: RedisPgConnectorTokenStore, redis: FlakyRedis) -> None:
    whole = stored(
        session_expires_at=_future(),
        visibility="shared",
        account_identity="acc-1",
        details={"email": "alice@acme.test"},
        settings={"max_items": 5, "group": {"names": ["a", "b"]}},
        enabled_sub_services=["mail"],
        granted_scopes=["mail.read"],
        scopes_wanted=["mail.send"],
        access_token_expires_at=_future(),
        grant=ConnectionGrant(issuer="https://id.acme.test", client_id="c-1"),
        state="error",
        state_text="the service answered 500",
        transferred_by="user:bob",
        transferred_at=_past(),
    )
    await store.put(whole)
    assert await store.get(CID) == whole
    assert await store.get(CID, durable=True) == whole


async def test_a_cached_connection_is_served_without_the_database(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    await store.put(stored())
    pg.executed.clear()
    assert await store.get(CID) == stored()
    assert pg.executed == []


async def test_a_durable_read_never_reads_the_cache(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    await store.put(stored(blob=b"cached"))
    pg.keep(stored(blob=b"stored"))
    assert await store.get(CID) == stored(blob=b"cached")
    assert await store.get(CID, durable=True) == stored(blob=b"stored")


async def test_a_miss_reads_the_database_and_fills_the_cache(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    pg.keep(stored(), version=7)
    assert await store.get(CID) == stored()
    assert (await redis.entry(CID))[b"ver"] == b"7"


async def test_a_missing_connection_is_none(store: RedisPgConnectorTokenStore) -> None:
    assert await store.get(CID) is None


async def test_an_id_is_read_in_its_canonical_form(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    pg.keep(stored("abcdefab-cdef-4abc-8def-abcdefabcdef"))
    assert await store.get("ABCDEFAB-CDEF-4ABC-8DEF-ABCDEFABCDEF") is not None


@pytest.mark.parametrize("connection_id", ["not-a-uuid", CID.replace("-", ""), f"{{{CID}}}"])
@pytest.mark.parametrize("read", ["get", "delete"])
async def test_a_malformed_id_is_refused(store: RedisPgConnectorTokenStore, read: str, connection_id: str) -> None:
    with pytest.raises(MalformedConnectionIdError):
        await getattr(store, read)(connection_id)


async def test_a_cache_that_does_not_answer_is_read_past(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis, caplog: pytest.LogCaptureFixture
) -> None:
    pg.keep(stored())
    redis.down = {"hmget"}
    with caplog.at_level(logging.WARNING):
        assert await store.get(CID) == stored()
    assert CID in caplog.text


async def test_a_lapsed_connection_is_missing_but_to_the_read_that_asks(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    lapsed = stored(session_expires_at=_past())
    pg.keep(lapsed)
    assert await store.get(CID) is None
    assert await store.get(CID, include_expired=True) == lapsed
    assert b"blob" not in await redis.entry(CID)
    assert await store.get(CID) is None


# -- put ---------------------------------------------------------------------


async def test_create_only_refuses_a_standing_connection(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    await store.put(stored(blob=b"first"), create_only=True)
    with pytest.raises(ConnectorError, match="already exists"):
        await store.put(stored(blob=b"second"), create_only=True)
    assert pg.held(CID).blob == b"first"


async def test_create_only_and_expected_blob_exclude_each_other(store: RedisPgConnectorTokenStore) -> None:
    with pytest.raises(ValueError, match="mutually exclusive"):
        await store.put(stored(), create_only=True, expected_blob=b"x")


async def test_an_upsert_writes_the_connection_whole(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    await store.put(stored())
    first = pg.version(CID)
    moved = stored(blob=b"moved", owner="user:bob", state="expired")
    assert await store.put(moved) is True
    assert pg.held(CID) == moved
    assert pg.version(CID) > first
    assert await store.get(CID) == moved


async def test_a_compare_and_set_commits_on_the_blob_it_names(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    await store.put(stored(blob=b"old"))
    renewed = stored(blob=b"new", granted_scopes=["mail.read"])
    assert await store.put(renewed, expected_blob=b"old") is True
    assert pg.held(CID) == renewed
    assert await store.get(CID) == renewed


async def test_a_lost_compare_and_set_writes_nothing(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    pg.keep(stored(blob=b"peer"))
    assert await store.put(stored(blob=b"mine"), expected_blob=b"old") is False
    assert await store.put(stored(CID2, b"mine"), expected_blob=b"old") is False
    assert pg.held(CID).blob == b"peer"
    assert CID2 not in pg.rows


async def test_a_lost_compare_and_set_leaves_the_accounts_lapsed_holder(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    pg.keep(
        stored(single=None, account_identity="acc-1", session_expires_at=_past()),
        stored(CID2, b"peer", single=None),
    )
    claiming = stored(CID2, b"mine", single=None, account_identity="acc-1")
    assert await store.put(claiming, expected_blob=b"old") is False
    assert CID in pg.rows


async def test_a_held_slot_refuses_every_write_that_claims_it(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    pg.keep(stored(session_expires_at=_past()), stored(CID2, single=False))
    claims: list[dict[str, Any]] = [{"create_only": True}, {}, {"expected_blob": b"sealed"}]
    for claim in claims:
        with pytest.raises(ConnectionSlotTakenError, match="already holds a private connection of 'user:alice'"):
            await store.put(stored(CID2 if "expected_blob" in claim else CID3), **claim)
    # Another owner's slot, and a record beside the slot, are free.
    await store.put(stored(CID3, owner="user:bob"))


async def test_a_held_shared_slot_names_no_owner(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    pg.keep(stored(visibility="shared", owner="user:bob"))
    with pytest.raises(ConnectionSlotTakenError) as caught:
        await store.put(stored(CID2, visibility="shared"))
    assert str(caught.value) == "connector 'acme' already holds a shared connection"


async def test_an_account_a_live_connection_holds_is_refused(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    pg.keep(stored(single=None, account_identity="acc-1"))
    with pytest.raises(ConnectionAccountTakenError, match="acc-1 is already connected"):
        await store.put(stored(CID2, owner="user:bob", single=None, account_identity="acc-1"), create_only=True)
    assert set(pg.rows) == {CID}


@pytest.mark.parametrize(
    "free",
    [
        {"state": "revoked"},
        {"connector_id": "other"},
        {"account_identity": "acc-2"},
        {"account_identity": None},
        {"single": False},
    ],
)
async def test_an_account_no_connection_of_the_connector_holds_is_free(
    store: RedisPgConnectorTokenStore, pg: FakePg, free: dict[str, Any]
) -> None:
    pg.keep(stored(**{"single": None, "account_identity": "acc-1", **free}))
    await store.put(stored(CID2, single=None, account_identity="acc-1"), create_only=True)
    assert set(pg.rows) == {CID, CID2}


async def test_the_write_that_claims_an_account_deletes_its_lapsed_holder(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    pg.keep(stored(single=None, account_identity="acc-1", session_expires_at=_past()), version=5)
    await store.put(stored(CID2, single=None, account_identity="acc-1"), create_only=True)
    assert set(pg.rows) == {CID2}
    assert await redis.entry(CID) == {b"ver": b"5"}


async def test_a_revoked_record_claims_no_account(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    pg.keep(stored(single=None, account_identity="acc-1", session_expires_at=_past()))
    await store.put(stored(CID2, b"", single=None, account_identity="acc-1", state="revoked"))
    assert set(pg.rows) == {CID, CID2}


async def test_another_unique_violation_is_raised_as_it_is(
    store: RedisPgConnectorTokenStore, pg: FakePg, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Other(UniqueViolation):
        diag: Any = SimpleNamespace(constraint_name="some_other_index")

    def refuse(new: dict[str, Any]) -> None:
        raise _Other

    monkeypatch.setattr(pg, "check_indexes", refuse)
    with pytest.raises(_Other):
        await store.put(stored())
    with pytest.raises(_Other):
        await store.restore([stored()], overwrite=True)


# -- the cache beside the writes -----------------------------------------------


async def test_a_failed_cache_write_leaves_no_older_entry(store: RedisPgConnectorTokenStore, redis: FlakyRedis) -> None:
    await store.put(stored(blob=b"old"))
    redis.down = {"eval"}
    assert await store.put(stored(blob=b"new"), expected_blob=b"old") is True
    assert (await store.get(CID)) == stored(blob=b"new")


async def test_an_entry_that_could_not_be_dropped_is_logged(
    store: RedisPgConnectorTokenStore, redis: FlakyRedis, caplog: pytest.LogCaptureFixture
) -> None:
    redis.down = {"eval", "delete"}
    with caplog.at_level(logging.ERROR):
        await store.put(stored())
    assert f"the cached entry of connection {CID} could not be dropped" in caplog.text


async def test_a_write_after_a_cache_outage_lands_on_the_second_try(
    store: RedisPgConnectorTokenStore, redis: FlakyRedis
) -> None:
    """The outage ate one write's cache entry, so the next writer reads the entry before it."""
    await store.put(stored(blob=b"old"))
    redis.down = {"eval", "delete"}
    await store.put(stored(blob=b"written in the outage"), expected_blob=b"old")
    redis.down = set()

    read = await store.get(CID)
    assert read is not None
    if not await store.put(stored(blob=b"renewed"), expected_blob=read.blob):
        read = await store.get(CID)
        assert read is not None
        assert await store.put(stored(blob=b"renewed"), expected_blob=read.blob) is True
    assert await store.get(CID) == stored(blob=b"renewed")


@pytest.mark.parametrize("session_expires_at", [None, datetime(2999, 1, 1, tzinfo=UTC)])
async def test_an_entry_an_outage_left_behind_is_soon_gone(
    store: RedisPgConnectorTokenStore, redis: FlakyRedis, session_expires_at: datetime | None
) -> None:
    await store.put(stored(session_expires_at=session_expires_at))
    assert 0 < await redis.real.ttl(f"connectors:rec:{CID}") <= 60


async def test_an_entry_ends_with_its_session(store: RedisPgConnectorTokenStore, redis: FlakyRedis) -> None:
    await store.put(stored(session_expires_at=datetime.now(UTC) + timedelta(seconds=10)))
    assert 0 < await redis.real.ttl(f"connectors:rec:{CID}") <= 10


# -- delete --------------------------------------------------------------------


async def test_a_deleted_connection_is_gone_from_both(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    await store.put(stored())
    version = pg.version(CID)
    await store.delete(CID)
    assert pg.rows == {}
    assert await redis.entry(CID) == {b"ver": str(version).encode()}
    assert await store.get(CID) is None


async def test_deleting_a_missing_row_drops_the_entry_left_of_it(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    await store.put(stored())
    pg.rows.clear()
    await store.delete(CID)
    assert await redis.entry(CID) == {}


async def test_a_failed_tombstone_drops_the_entry(store: RedisPgConnectorTokenStore, redis: FlakyRedis) -> None:
    await store.put(stored())
    redis.down = {"eval"}
    await store.delete(CID)
    assert await redis.entry(CID) == {}


async def test_the_lapsed_holder_of_a_slot_is_deleted_and_returned(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    lapsed = stored(session_expires_at=_past())
    pg.keep(lapsed, stored(CID2, owner="user:bob", session_expires_at=_past()), version=4)
    assert await store.delete_lapsed_slot_holder(PRIVATE, claimant=CID3) == lapsed
    assert set(pg.rows) == {CID2}
    assert await redis.entry(CID) == {b"ver": b"4"}


@pytest.mark.parametrize(
    ("facts", "claimant"),
    [
        ({"session_expires_at": datetime(2999, 1, 1, tzinfo=UTC)}, CID2),
        ({"session_expires_at": None}, CID2),
        ({"session_expires_at": datetime(2000, 1, 1, tzinfo=UTC)}, CID),
        ({"session_expires_at": datetime(2000, 1, 1, tzinfo=UTC), "single": False}, CID2),
        ({"session_expires_at": datetime(2000, 1, 1, tzinfo=UTC), "visibility": "shared"}, CID2),
    ],
    ids=["live", "no end", "the claimant", "beside the slot", "another slot"],
)
async def test_nothing_else_is_deleted_for_a_slot(
    store: RedisPgConnectorTokenStore, pg: FakePg, facts: dict[str, Any], claimant: str
) -> None:
    pg.keep(stored(**facts))
    assert await store.delete_lapsed_slot_holder(PRIVATE, claimant=claimant) is None
    assert set(pg.rows) == {CID}


# -- the reads of many -----------------------------------------------------------


async def test_the_live_connections_are_read_at_once_in_order(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    live, other, lapsed = stored(CID2), stored(connector_id="other"), stored(CID3, session_expires_at=_past())
    pg.keep(live, other, lapsed)
    assert await store.live_connections() == [other, live]
    assert await store.live_connections("acme") == [live]
    assert len(pg.executed) == 2


async def test_a_principal_uses_its_own_and_the_shared_connections(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    own = stored()
    shared = stored(CID2, owner="user:bob", visibility="shared")
    pg.keep(own, shared, stored(CID3, owner="user:carol"))
    assert await store.usable_connections("acme", "user:alice") == [own, shared]
    assert await store.usable_connections("acme", "user:dave") == [shared]
    assert await store.usable_connections("other", "user:alice") == []


async def test_the_live_connection_of_an_account(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    holder = stored(single=None, account_identity="acc-1")
    pg.keep(
        holder,
        stored(CID2, single=None, account_identity="acc-2", session_expires_at=_past()),
        stored(CID3, single=None, account_identity="acc-3", state="revoked"),
    )
    assert await store.account_connection("acme", "acc-1") == holder
    for account in ("acc-2", "acc-3", "acc-4"):
        assert await store.account_connection("acme", account) is None


async def test_a_slots_holder_is_named_lapsed_or_live(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    pg.keep(
        stored(session_expires_at=_past()),
        stored(CID2, owner="user:bob", visibility="shared"),
        stored(CID3, owner="user:carol", single=False),
    )
    assert await store.slot_holder(PRIVATE) == SlotHolder(connection_id=CID, lapsed=True)
    assert await store.slot_holder(SHARED) == SlotHolder(connection_id=CID2, lapsed=False)
    carols = ConnectionSlot(connector_id="acme", owner="user:carol", visibility="private")
    assert await store.slot_holder(carols) is None


async def test_the_whole_listing_carries_the_lapsed_ones(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    live, lapsed = stored(CID2), stored(CID, session_expires_at=_past(), single=False)
    pg.keep(live, lapsed)
    assert await store.list_all_including_expired() == [lapsed, live]


# -- the blob alone ------------------------------------------------------------------


async def test_the_blob_alone_is_rewritten(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    ends = _future()
    await store.put(stored(blob=b"old", session_expires_at=ends))
    read = pg.held(CID)
    assert await store.rewrite_blob(read, b"new") is True
    assert pg.held(CID) == stored(blob=b"new", session_expires_at=ends)
    assert await store.get(CID) == stored(blob=b"new", session_expires_at=ends)
    assert await store.rewrite_blob(read, b"newer") is False
    assert await store.rewrite_blob(stored(CID2, b"old"), b"new") is False


async def test_a_rewritten_blob_is_served_with_the_sessions_end_as_it_stands(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    await store.put(stored(blob=b"old", session_expires_at=_future()))
    read = pg.held(CID)
    moved_on = _future() + timedelta(days=30)
    await store.put(stored(blob=b"old", session_expires_at=moved_on), expected_blob=b"old")
    assert await store.rewrite_blob(read, b"new") is True
    assert pg.held(CID) == stored(blob=b"new", session_expires_at=moved_on)
    assert await store.get(CID) == stored(blob=b"new", session_expires_at=moved_on)


# -- the ending ------------------------------------------------------------------------


async def test_an_ending_writes_every_connection_of_the_connector_revoked(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    held = stored(access_token_expires_at=_future())
    many = stored(CID2, single=None, state="error", state_text="refused", session_expires_at=_past())
    pg.keep(
        held,
        many,
        stored(CID3, b"", single=False, state="revoked", vendor_revocation="failed"),
        stored("44444444-4444-4444-8444-444444444444", connector_id="other"),
    )
    assert await store.get(CID) == held
    before = {cid: dict(row) for cid, row in pg.rows.items()}
    ends = _future()

    ended = await store.end_connections("acme", state_text="Acme was changed", session_expires_at=ends)

    assert [one.was for one in ended] == [held, many]
    revoked: dict[str, Any] = {"state": "revoked", "state_text": "Acme was changed"}
    assert pg.held(CID) == stored(CID, b"", ends, single=False, **revoked)
    assert pg.held(CID2) == stored(CID2, b"", ends, single=None, **revoked)
    assert {cid: row for cid, row in pg.rows.items() if cid not in (CID, CID2)} == {
        cid: row for cid, row in before.items() if cid not in (CID, CID2)
    }
    assert await store.get(CID) == pg.held(CID)


async def test_an_ending_on_the_acts_connection_leaves_the_cache_to_its_commit(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    await store.put(stored())
    ended = await store.end_connections_on(
        pg.connection(), "acme", state_text="Acme was changed", session_expires_at=_future()
    )
    assert await store.get(CID) == stored()
    await store.uncache_ended(ended)
    assert await store.get(CID) == pg.held(CID)


# -- restore -----------------------------------------------------------------------------


async def test_a_restore_creates_updates_and_skips(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    pg.keep(stored(blob=b"standing"))
    both = [stored(blob=b"restored"), stored(CID2, b"restored", owner="user:bob")]
    assert await store.restore(both, overwrite=False) == [
        RestoreRowResult(CID, "skipped_existing"),
        RestoreRowResult(CID2, "created"),
    ]
    assert pg.held(CID).blob == b"standing"
    assert await store.restore(both, overwrite=True) == [
        RestoreRowResult(CID, "updated"),
        RestoreRowResult(CID2, "updated"),
    ]
    assert pg.held(CID).blob == b"restored"


async def test_a_restore_locks_its_connections_before_it_reads_which_exist(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    await store.restore([stored(), stored(CID2, owner="user:bob")], overwrite=True)
    statements = [sql for sql, _ in pg.executed]
    assert "pg_advisory_xact_lock" in statements[0]
    assert len(pg.executed[0][1][1]) == 2
    assert statements[1].startswith("SELECT connection_id FROM")


async def test_a_restore_moves_the_cache_after_its_commit(
    store: RedisPgConnectorTokenStore, pg: FakePg, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.put(stored(blob=b"old"))
    install = store._cache.install
    open_transactions: list[int] = []

    async def watched(*args: Any) -> None:
        open_transactions.append(pg.transactions)
        await install(*args)

    monkeypatch.setattr(store._cache, "install", watched)
    await store.restore([stored(blob=b"restored")], overwrite=True)
    assert open_transactions == [0]
    assert await store.get(CID) == stored(blob=b"restored")


async def test_a_restore_into_a_new_database_is_served_past_the_cache_kept(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    await store.put(stored(blob=b"before"))
    for blob in (b"1", b"2", b"3"):
        await store.put(stored(blob=blob))
    pg.rows.clear()
    await store.restore([stored(blob=b"restored")], overwrite=False)
    assert await store.get(CID) == stored(blob=b"restored")
    assert await store.put(stored(blob=b"refreshed"), expected_blob=b"restored") is True
    assert await store.get(CID) == stored(blob=b"refreshed")


async def test_a_restore_refuses_a_held_claim_and_restores_the_rest(
    store: RedisPgConnectorTokenStore, pg: FakePg
) -> None:
    pg.keep(
        stored(visibility="shared", owner="user:bob"),
        stored("44444444-4444-4444-8444-444444444444", connector_id="many", single=None, account_identity="acc-1"),
    )
    results = await store.restore(
        [
            stored(CID2, visibility="shared"),
            stored("55555555-5555-4555-8555-555555555555", connector_id="many", single=None, account_identity="acc-1"),
            stored(CID3),
        ],
        overwrite=True,
    )
    assert results == [
        RestoreRowResult(CID2, "refused", "connector 'acme' already holds a shared connection"),
        RestoreRowResult("55555555-5555-4555-8555-555555555555", "refused", "acc-1 is already connected"),
        RestoreRowResult(CID3, "created"),
    ]


async def test_a_restored_account_takes_its_lapsed_holders_place(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    pg.keep(stored(single=None, account_identity="acc-1", session_expires_at=_past()), version=3)
    restored = stored(CID2, single=None, account_identity="acc-1")
    assert await store.restore([restored], overwrite=False) == [RestoreRowResult(CID2, "created")]
    assert set(pg.rows) == {CID2}
    assert await redis.entry(CID) == {b"ver": b"3"}


async def test_a_lapsed_restored_row_is_served_by_nothing(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    await store.put(stored(blob=b"old"))
    await store.restore([stored(blob=b"lapsed", session_expires_at=_past())], overwrite=True)
    assert await redis.entry(CID) == {b"ver": str(pg.version(CID)).encode()}
    assert await store.get(CID) is None


async def test_a_restore_that_cannot_move_the_cache_raises_with_its_rows_kept(
    store: RedisPgConnectorTokenStore, pg: FakePg, redis: FlakyRedis
) -> None:
    redis.down = {"eval"}
    with pytest.raises(ConnectionError):
        await store.restore([stored()], overwrite=True)
    assert pg.held(CID) == stored()


async def test_a_version_is_read_off_the_clock(store: RedisPgConnectorTokenStore, pg: FakePg) -> None:
    started = int(time.time() * 1_000_000)
    await store.put(stored())
    assert pg.version(CID) >= started
