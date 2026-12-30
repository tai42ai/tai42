"""The session ledger's cases, each driven against a :class:`LedgerStore` on whichever Redis the caller binds.

One case per outcome of each script: the create's take on a free key, over kept disks, as the wake,
and its refusals; the take of a lapsed claim; every write of a claimant, its own and a stranger's;
the writes of a session with no claim, conditional on the row as read; the entries of the ends in flight;
and the kept-disks entry at each of its writers and clearers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast

from tai42_contract.sandbox import SandboxDurability

from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.ledger import (
    ActOutcome,
    CreateOutcome,
    LapsedTakeOutcome,
    LedgerStore,
    SessionLedger,
    SessionRow,
)

# The silence bound of a claim a case leaves to lapse, and a wait past it.
_SHORT_SECONDS = 0.05
_PAST_SHORT_SECONDS = 0.15


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp() -> str:
    return _now().isoformat()


def _ledger(store: LedgerStore) -> SessionLedger:
    return SessionLedger(store, now=_now)


def _claim() -> Claim:
    return Claim.new(60)


def _short_claim() -> Claim:
    return Claim.new(_SHORT_SECONDS)


def a_creating_row(key: str, *, durability: SandboxDurability = "persistent") -> SessionRow:
    """A create's new row of ``key``, every field of its spec set."""
    return SessionRow(
        id=Claim.new(1).token,
        workspace_key=key,
        state="creating",
        durability=durability,
        state_cause=None,
        state_detail=None,
        image="img",
        cache_key=None,
        spec_digest="sha256:0",
        network="internal",
        isolation="container",
        cpu=1.5,
        memory_mb=512,
        home_path="/home/user",
        ttl_seconds=60,
        expires_at=None,
        created_at="2020-01-01T00:00:00+00:00",
        workspace_path=None,
        provider_ref=None,
        labels={"team": "x"},
    )


def _as_running(row: SessionRow) -> SessionRow:
    return replace(
        row,
        state="running",
        workspace_path="/workspace",
        expires_at="2020-01-01T00:01:00+00:00",
        provider_ref={"name": "compute-1", "parts": ["a", 1, None]},
    )


async def _kept(store: LedgerStore, key: str) -> bool:
    async with store.client() as redis:
        return bool(await cast("Any", redis.exists(store.key("kept", key))))


async def _indexed_ids(store: LedgerStore) -> set[str]:
    async with store.client() as redis:
        return await cast("Any", redis.smembers(store.key("sessions")))


async def _read(ledger: SessionLedger, row_id: str) -> SessionRow:
    row = await ledger.read_row(row_id)
    assert row is not None
    return row


async def _creating(
    ledger: SessionLedger, key: str, claim: Claim, *, durability: SandboxDurability = "persistent"
) -> SessionRow:
    row = a_creating_row(key, durability=durability)
    assert (await ledger.take_for_create(row, claim)).outcome is CreateOutcome.FIRST
    return row


async def _running(ledger: SessionLedger, key: str, *, durability: SandboxDurability = "persistent") -> SessionRow:
    claim = _claim()
    row = await _creating(ledger, key, claim, durability=durability)
    assert await ledger.write_running(_as_running(row), claim, updated_at=_stamp())
    return await _read(ledger, row.id)


async def _asleep(ledger: SessionLedger, key: str) -> SessionRow:
    running = await _running(ledger, key)
    written = await ledger.write_asleep(running, cause="recovered", detail="no compute")
    assert written is ActOutcome.WRITTEN
    return await _read(ledger, running.id)


async def _waking(ledger: SessionLedger, key: str, claim: Claim) -> SessionRow:
    """The ``asleep`` row of ``key`` as a wake took it under ``claim``."""
    asleep = await _asleep(ledger, key)
    taken = await ledger.take_for_create(a_creating_row(key), claim)
    assert (taken.outcome, taken.row) == (CreateOutcome.WAKE, asleep)
    return asleep


# -- the create's take ---------------------------------------------------------


async def a_create_on_a_free_key_writes_its_creating_row_its_index_entry_and_its_claim(store: LedgerStore) -> None:
    ledger, claim, row = _ledger(store), _claim(), a_creating_row("free")
    before = _now()
    taken = await ledger.take_for_create(row, claim)

    assert (taken.outcome, taken.row) == (CreateOutcome.FIRST, row)
    read = await _read(ledger, row.id)
    assert read == replace(row, updated_at=read.updated_at, claim=claim.token, claim_until=read.claim_until)
    assert read.updated_at is not None
    assert datetime.fromisoformat(read.updated_at) >= before
    assert read.claim_until is not None
    assert abs(read.claim_until / 1000 - (before.timestamp() + 60)) < 30
    assert await ledger.read_workspace_row("free") == read
    assert await ledger.list_rows() == [read]
    assert not await _kept(store, "free")


async def two_creates_on_one_free_key_leave_one_row(store: LedgerStore) -> None:
    ledger = _ledger(store)
    taken = await asyncio.gather(*(ledger.take_for_create(a_creating_row("race"), _claim()) for _ in range(2)))
    assert sorted(take.outcome for take in taken) == [CreateOutcome.FIRST, CreateOutcome.HELD]
    assert len(await ledger.list_rows()) == 1


async def a_create_over_a_creating_row_is_held_whether_its_claim_is_live_or_lapsed(store: LedgerStore) -> None:
    ledger = _ledger(store)
    for key, claim in (("live", _claim()), ("lapsed", _short_claim())):
        row = await _creating(ledger, key, claim)
        await asyncio.sleep(_PAST_SHORT_SECONDS)
        before = await _read(ledger, row.id)
        for durability in ("persistent", "ephemeral"):
            taken = await ledger.take_for_create(a_creating_row(key, durability=durability), _claim())
            assert (taken.outcome, taken.row) == (CreateOutcome.HELD, None)
        assert await _read(ledger, row.id) == before


async def a_create_over_a_running_row_is_held_and_changes_nothing(store: LedgerStore) -> None:
    ledger = _ledger(store)
    running = await _running(ledger, "up")
    for durability in ("persistent", "ephemeral"):
        taken = await ledger.take_for_create(a_creating_row("up", durability=durability), _claim())
        assert (taken.outcome, taken.row) == (CreateOutcome.HELD, None)
    assert await ledger.list_rows() == [running]


async def a_persistent_create_over_kept_disks_adopts_them_and_leaves_their_entry(store: LedgerStore) -> None:
    ledger = _ledger(store)
    assert await ledger.remove_ended(await _running(ledger, "kept"), disks_removed=False) is ActOutcome.WRITTEN
    row = a_creating_row("kept")
    taken = await ledger.take_for_create(row, _claim())
    assert (taken.outcome, taken.row) == (CreateOutcome.ADOPTION, row)
    assert (await _read(ledger, row.id)).state == "creating"
    assert await _kept(store, "kept")


async def an_ephemeral_create_over_kept_disks_is_refused_and_writes_nothing(store: LedgerStore) -> None:
    ledger = _ledger(store)
    await ledger.remove_ended(await _running(ledger, "kept"), disks_removed=False)
    taken = await ledger.take_for_create(a_creating_row("kept", durability="ephemeral"), _claim())
    assert (taken.outcome, taken.row) == (CreateOutcome.DURABLE_DISKS, None)
    assert await ledger.read_workspace_row("kept") is None
    assert await ledger.list_rows() == []
    assert await _kept(store, "kept")


# -- the wake ------------------------------------------------------------------


async def a_wake_takes_the_asleep_row_keeps_its_spec_and_records_its_disks_kept(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    asleep = await _waking(ledger, "wake", claim)
    waking = await _read(ledger, asleep.id)
    assert waking == replace(
        asleep,
        state="creating",
        state_cause=None,
        state_detail=None,
        updated_at=waking.updated_at,
        claim=claim.token,
        claim_until=waking.claim_until,
    )
    assert waking.provider_ref == {"name": "compute-1", "parts": ["a", 1, None]}
    assert waking.updated_at != asleep.updated_at
    assert await ledger.list_rows() == [waking]
    assert await _kept(store, "wake")


async def an_ephemeral_create_over_an_asleep_row_is_refused_before_the_take(store: LedgerStore) -> None:
    ledger = _ledger(store)
    asleep = await _asleep(ledger, "wake")
    taken = await ledger.take_for_create(a_creating_row("wake", durability="ephemeral"), _claim())
    assert (taken.outcome, taken.row) == (CreateOutcome.DURABLE_DISKS, None)
    assert await _read(ledger, asleep.id) == asleep
    assert not await _kept(store, "wake")


async def two_wakes_of_one_asleep_row_take_it_once(store: LedgerStore) -> None:
    ledger = _ledger(store)
    asleep = await _asleep(ledger, "wakers")
    claims = [_claim(), _claim()]
    taken = await asyncio.gather(*(ledger.take_for_create(a_creating_row("wakers"), claim) for claim in claims))
    assert sorted(take.outcome for take in taken) == [CreateOutcome.HELD, CreateOutcome.WAKE]
    winner = next(claim for claim, take in zip(claims, taken, strict=True) if take.outcome is CreateOutcome.WAKE)
    assert (await _read(ledger, asleep.id)).claim == winner.token


# -- a claimant's writes -------------------------------------------------------


async def a_renewal_moves_the_claim_s_end_and_nothing_else(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    row = await _creating(ledger, "renew", claim)
    before = await _read(ledger, row.id)
    await asyncio.sleep(0.02)
    assert await ledger.renew(row.id, claim)
    after = await _read(ledger, row.id)
    assert before.claim_until is not None
    assert after.claim_until is not None
    assert after.claim_until > before.claim_until
    assert after == replace(before, claim_until=after.claim_until)


async def a_first_create_records_its_disks_kept_and_renews_its_claim(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    row = await _creating(ledger, "disks", claim)
    before = await _read(ledger, row.id)
    await asyncio.sleep(0.02)
    assert await ledger.record_kept_disks(row, claim)
    after = await _read(ledger, row.id)
    assert before.claim_until is not None
    assert after.claim_until is not None
    assert after.claim_until > before.claim_until
    assert await _kept(store, "disks")


async def a_running_write_stores_the_row_whole_at_its_stamp_ends_the_claim_and_clears_the_kept_entry(
    store: LedgerStore,
) -> None:
    ledger, claim = _ledger(store), _claim()
    row = await _creating(ledger, "whole", claim)
    await ledger.record_kept_disks(row, claim)
    running, stamp = _as_running(row), "2030-01-01T00:00:00.000001+00:00"
    assert await ledger.write_running(running, claim, updated_at=stamp)
    read = await _read(ledger, row.id)
    assert read == replace(running, updated_at=stamp)
    assert (read.claim, read.claim_until) == (None, None)
    assert not await _kept(store, "whole")


async def a_wake_s_running_write_replaces_the_spec_and_clears_the_kept_entry(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    asleep = await _waking(ledger, "respec", claim)
    woken = replace(
        asleep,
        state="running",
        state_cause=None,
        state_detail=None,
        image=None,
        cache_key="sha256:env",
        isolation=None,
        cpu=None,
        memory_mb=None,
        ttl_seconds=None,
        expires_at=None,
        labels={},
        provider_ref={"name": "compute-2"},
    )
    assert await ledger.write_running(woken, claim, updated_at=_stamp())
    read = await _read(ledger, asleep.id)
    assert read == replace(woken, updated_at=read.updated_at)
    assert not await _kept(store, "respec")


async def a_wake_s_limb_puts_the_row_back_asleep_as_it_was_and_clears_the_kept_entry(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    asleep = await _waking(ledger, "back", claim)
    assert await ledger.put_back_asleep(asleep, claim)
    read = await _read(ledger, asleep.id)
    assert read == replace(asleep, updated_at=read.updated_at)
    assert (read.state, read.state_cause, read.state_detail) == ("asleep", "recovered", "no compute")
    assert not await _kept(store, "back")


async def a_new_row_s_limb_removes_the_row_and_leaves_the_kept_entry_as_it_stands(store: LedgerStore) -> None:
    ledger = _ledger(store)
    for key, recorded in (("made", True), ("unmade", False)):
        claim = _claim()
        row = await _creating(ledger, key, claim)
        if recorded:
            await ledger.record_kept_disks(row, claim)
        assert await ledger.remove_claimed(row, claim, disks_removed=False)
        assert await ledger.read_row(row.id) is None
        assert await ledger.read_workspace_row(key) is None
        assert await _kept(store, key) is recorded
    assert await _indexed_ids(store) == set()


async def a_claimant_that_removed_the_disks_clears_the_kept_entry_with_the_row(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    row = await _creating(ledger, "gone", claim)
    await ledger.record_kept_disks(row, claim)
    assert await ledger.remove_claimed(row, claim, disks_removed=True)
    assert await ledger.read_workspace_row("gone") is None
    assert not await _kept(store, "gone")


async def no_write_of_a_stranger_s_claim_changes_anything(store: LedgerStore) -> None:
    ledger, claim, stranger = _ledger(store), _claim(), _claim()
    asleep = await _waking(ledger, "fence", claim)
    before = await _read(ledger, asleep.id)
    assert not await ledger.renew(asleep.id, stranger)
    assert not await ledger.write_running(_as_running(asleep), stranger, updated_at=_stamp())
    assert not await ledger.put_back_asleep(asleep, stranger)
    assert not await ledger.remove_claimed(asleep, stranger, disks_removed=True)
    assert await _read(ledger, asleep.id) == before
    assert await _kept(store, "fence")

    row = await _creating(ledger, "fence-new", _claim())
    assert not await ledger.record_kept_disks(row, stranger)
    assert not await _kept(store, "fence-new")


async def no_write_of_a_claim_that_ended_changes_anything(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    row = await _creating(ledger, "ended", claim)
    assert await ledger.write_running(_as_running(row), claim, updated_at=_stamp())
    running = await _read(ledger, row.id)
    assert not await ledger.renew(row.id, claim)
    assert not await ledger.remove_claimed(row, claim, disks_removed=True)
    assert await _read(ledger, row.id) == running

    await ledger.remove_ended(running, disks_removed=True)
    assert not await ledger.renew(row.id, claim)
    assert not await ledger.write_running(_as_running(row), claim, updated_at=_stamp())
    assert await ledger.read_row(row.id) is None


# -- the take of a lapsed claim ------------------------------------------------


async def a_lapsed_claim_is_taken_once_and_its_former_holder_writes_nothing(store: LedgerStore) -> None:
    ledger, former = _ledger(store), _short_claim()
    row = await _creating(ledger, "lapse", former)
    await asyncio.sleep(_PAST_SHORT_SECONDS)
    takers = [_claim(), _claim()]
    taken = await asyncio.gather(*(ledger.take_lapsed_create(row.id, taker) for taker in takers))
    assert sorted(taken) == [LapsedTakeOutcome.LIVE, LapsedTakeOutcome.TAKEN]
    assert not await ledger.renew(row.id, former)
    assert not await ledger.write_running(_as_running(row), former, updated_at=_stamp())
    winner = takers[taken.index(LapsedTakeOutcome.TAKEN)]
    read = await _read(ledger, row.id)
    assert (read.state, read.claim) == ("creating", winner.token)
    assert await ledger.remove_claimed(row, winner, disks_removed=False)


async def a_live_claim_is_not_taken(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    row = await _creating(ledger, "alive", claim)
    assert await ledger.take_lapsed_create(row.id, _claim()) is LapsedTakeOutcome.LIVE
    assert (await _read(ledger, row.id)).claim == claim.token


async def a_silent_claim_nobody_took_is_still_its_holder_s(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _short_claim()
    row = await _creating(ledger, "silent", claim)
    await asyncio.sleep(_PAST_SHORT_SECONDS)
    assert await ledger.renew(row.id, Claim(token=claim.token, timeout_seconds=60))
    assert await ledger.take_lapsed_create(row.id, _claim()) is LapsedTakeOutcome.LIVE


async def a_claim_its_holder_lapses_is_taken_at_once_and_a_stranger_s_lapse_changes_nothing(
    store: LedgerStore,
) -> None:
    ledger, claim = _ledger(store), _claim()
    row = await _creating(ledger, "given-up", claim)
    before = await _read(ledger, row.id)
    assert not await ledger.lapse(row.id, _claim())
    assert await _read(ledger, row.id) == before
    assert await ledger.lapse(row.id, claim)
    assert (await _read(ledger, row.id)).state == "creating"
    assert await ledger.take_lapsed_create(row.id, _claim()) is LapsedTakeOutcome.TAKEN
    assert not await ledger.lapse(row.id, claim)
    assert await ledger.take_lapsed_create(row.id, _claim()) is LapsedTakeOutcome.LIVE


async def a_create_is_in_flight_while_its_row_is_creating_under_a_live_claim(store: LedgerStore) -> None:
    ledger = _ledger(store)
    live = await _creating(ledger, "in-flight", _claim())
    lapsed = await _creating(ledger, "lapsed", _short_claim())
    running = await _running(ledger, "up")
    await asyncio.sleep(_PAST_SHORT_SECONDS)
    assert await ledger.create_in_flight(live.id)
    assert not await ledger.create_in_flight(lapsed.id)
    assert not await ledger.create_in_flight(running.id)
    assert not await ledger.create_in_flight("sbx-gone")


async def a_row_that_is_gone_or_no_longer_creating_has_no_claim_to_take(store: LedgerStore) -> None:
    ledger = _ledger(store)
    running = await _running(ledger, "not-creating")
    for row_id in (running.id, "no-such-row"):
        assert await ledger.take_lapsed_create(row_id, _claim()) is LapsedTakeOutcome.NOT_CREATING
    assert await _read(ledger, running.id) == running
    assert await ledger.read_row("no-such-row") is None


# -- the writes of a session with no claim -------------------------------------


async def a_touch_writes_the_expiry_alone(store: LedgerStore) -> None:
    ledger = _ledger(store)
    running = await _running(ledger, "touch")
    assert await ledger.touch(running, expires_at="2030-01-01T00:00:00+00:00") is ActOutcome.WRITTEN
    assert await _read(ledger, running.id) == replace(running, expires_at="2030-01-01T00:00:00+00:00")


async def a_touch_moves_the_expiry_later_alone(store: LedgerStore) -> None:
    ledger = _ledger(store)
    running = await _running(ledger, "later")
    for asked, stands in (
        ("2030-01-01T00:00:01+00:00", "2030-01-01T00:00:01+00:00"),
        ("2030-01-01T00:00:00.999999+00:00", "2030-01-01T00:00:01+00:00"),
        ("2030-01-01T00:00:01.000001+00:00", "2030-01-01T00:00:01.000001+00:00"),
        ("2030-01-01T00:00:01+00:00", "2030-01-01T00:00:01.000001+00:00"),
        ("2029-12-31T23:59:59+00:00", "2030-01-01T00:00:01.000001+00:00"),
        ("2030-01-01T00:00:02+00:00", "2030-01-01T00:00:02+00:00"),
    ):
        assert await ledger.touch(running, expires_at=asked) is ActOutcome.WRITTEN
        assert await _read(ledger, running.id) == replace(running, expires_at=stands)


async def a_touch_of_a_gone_row_writes_no_row_back(store: LedgerStore) -> None:
    ledger = _ledger(store)
    gone = a_creating_row("gone")
    assert await ledger.touch(gone, expires_at="2030-01-01T00:00:00+00:00") is ActOutcome.GONE
    assert await ledger.read_row(gone.id) is None


async def a_touch_by_a_ttl_the_row_no_longer_has_writes_nothing(store: LedgerStore) -> None:
    ledger = _ledger(store)
    for key, ttl_seconds in (("longer", 3600), ("without", None)):
        read = await _running(ledger, key)
        await ledger.write_asleep(read, cause="sleep")
        claim = _claim()
        await ledger.take_for_create(a_creating_row(key), claim)
        await ledger.write_running(replace(read, ttl_seconds=ttl_seconds), claim, updated_at=_stamp())
        again = await _read(ledger, read.id)
        assert await ledger.touch(read, expires_at="2030-01-01T00:00:00+00:00") is ActOutcome.CHANGED
        assert await _read(ledger, read.id) == again


async def a_sleep_of_a_running_row_writes_its_cause_and_leaves_its_provider_ref(store: LedgerStore) -> None:
    ledger = _ledger(store)
    running = await _running(ledger, "sleep")
    assert await ledger.write_asleep(running, cause="sleep") is ActOutcome.WRITTEN
    read = await _read(ledger, running.id)
    assert read == replace(running, state="asleep", state_cause="sleep", updated_at=read.updated_at)
    assert read.updated_at != running.updated_at
    assert not await _kept(store, "sleep")


async def a_sleep_s_write_on_a_row_that_is_not_running_names_what_it_found(store: LedgerStore) -> None:
    ledger = _ledger(store)
    asleep = await _asleep(ledger, "asleep")
    assert await ledger.write_asleep(asleep, cause="sleep") is ActOutcome.ASLEEP
    assert await _read(ledger, asleep.id) == asleep

    creating = await _creating(ledger, "creating", _claim())
    assert await ledger.write_asleep(creating, cause="sleep") is ActOutcome.CREATING
    assert (await _read(ledger, creating.id)).state == "creating"

    gone = a_creating_row("gone")
    assert await ledger.write_asleep(gone, cause="sleep") is ActOutcome.GONE
    assert await ledger.read_row(gone.id) is None


async def an_ended_row_is_removed_and_its_kept_entry_follows_its_disks(store: LedgerStore) -> None:
    ledger = _ledger(store)
    ends: tuple[tuple[str, SandboxDurability, bool, bool], ...] = (
        ("persistent-kept", "persistent", False, True),
        ("persistent-removed", "persistent", True, False),
        ("ephemeral-kept", "ephemeral", False, False),
        ("ephemeral-removed", "ephemeral", True, False),
    )
    for key, durability, disks_removed, kept in ends:
        running = await _running(ledger, key, durability=durability)
        assert await ledger.remove_ended(running, disks_removed=disks_removed) is ActOutcome.WRITTEN
        assert await ledger.read_row(running.id) is None
        assert await ledger.read_workspace_row(key) is None
        assert await _kept(store, key) is kept
    asleep = await _asleep(ledger, "asleep")
    assert await ledger.remove_ended(asleep, disks_removed=False) is ActOutcome.WRITTEN
    assert await _kept(store, "asleep")
    assert await _indexed_ids(store) == set()


async def a_destroy_s_write_on_a_creating_or_gone_row_changes_nothing(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    asleep = await _waking(ledger, "woken", claim)
    assert await ledger.remove_ended(asleep, disks_removed=True) is ActOutcome.CREATING
    assert (await _read(ledger, asleep.id)).claim == claim.token
    assert await _kept(store, "woken")

    running = await _running(ledger, "twice")
    await ledger.remove_ended(running, disks_removed=True)
    successor = await _running(ledger, "twice")
    assert await ledger.remove_ended(running, disks_removed=False) is ActOutcome.GONE
    assert await ledger.read_workspace_row("twice") == successor
    assert not await _kept(store, "twice")


async def a_write_on_the_row_as_read_passes_a_touch_and_refuses_a_row_brought_up_again(store: LedgerStore) -> None:
    ledger = _ledger(store)
    read = await _running(ledger, "again")
    await ledger.write_asleep(read, cause="sleep")
    claim = _claim()
    await ledger.take_for_create(a_creating_row("again"), claim)
    await ledger.write_running(read, claim, updated_at=_stamp())
    again = await _read(ledger, read.id)
    assert await ledger.write_asleep(read, cause="recovered", detail="x") is ActOutcome.CHANGED
    assert await ledger.remove_ended(read, disks_removed=False) is ActOutcome.CHANGED
    assert await _read(ledger, read.id) == again

    await ledger.touch(again, expires_at="2030-01-01T00:00:00+00:00")
    assert await ledger.write_asleep(again, cause="recovered", detail="x") is ActOutcome.WRITTEN
    asleep = await _read(ledger, again.id)
    assert (asleep.state_cause, asleep.state_detail) == ("recovered", "x")
    assert await ledger.remove_ended(asleep, disks_removed=False) is ActOutcome.WRITTEN


# -- the entries of the ends in flight ------------------------------------------


def _token() -> str:
    return Claim.new(1).token


async def stored_entries(store: LedgerStore, row_id: str) -> dict[str, int]:
    """The entries of the ends in flight the row ``row_id`` holds: each end's token and its instant."""
    async with store.client() as redis:
        values: dict[str, str] = await cast("Any", redis.hgetall(store.key("session", row_id)))
    return {name.removeprefix("ending:"): int(value) for name, value in values.items() if name.startswith("ending:")}


async def an_end_begun_holds_its_entry_against_the_writes_that_heed_it_alone(store: LedgerStore) -> None:
    ledger = _ledger(store)
    slept, removed = await _running(ledger, "slept"), await _running(ledger, "removed")
    for row in (slept, removed):
        assert await ledger.begin_end(row, token=_token(), timeout_seconds=60) is ActOutcome.WRITTEN
        assert await ledger.write_asleep(row, cause="recovered", unless_ending=True) is ActOutcome.ENDING
        assert await ledger.remove_ended(row, disks_removed=False, unless_ending=True) is ActOutcome.ENDING
        assert await _read(ledger, row.id) == row
        assert await ledger.begin_end(row, token=_token(), timeout_seconds=60) is ActOutcome.WRITTEN
    assert await ledger.write_asleep(slept, cause="sleep") is ActOutcome.WRITTEN
    assert await ledger.remove_ended(removed, disks_removed=False) is ActOutcome.WRITTEN


async def _server_ms(store: LedgerStore) -> int:
    async with store.client() as redis:
        seconds, microseconds = await cast("Any", redis.time())
    return seconds * 1000 + microseconds // 1000


async def an_end_begun_writes_its_own_entry_to_its_instant(store: LedgerStore) -> None:
    ledger = _ledger(store)
    row = await _running(ledger, "entered")
    token = _token()
    before_ms = await _server_ms(store)
    assert await ledger.begin_end(row, token=token, timeout_seconds=60) is ActOutcome.WRITTEN
    after_ms = await _server_ms(store)
    entries = await stored_entries(store, row.id)
    assert list(entries) == [token]
    assert before_ms + 60_000 <= entries[token] <= after_ms + 60_000


async def the_entries_of_an_end_pass_by_themselves(store: LedgerStore) -> None:
    ledger = _ledger(store)
    slept, removed = await _running(ledger, "slept"), await _running(ledger, "removed")
    for row in (slept, removed):
        for _ in range(2):
            assert await ledger.begin_end(row, token=_token(), timeout_seconds=_SHORT_SECONDS) is ActOutcome.WRITTEN
    await asyncio.sleep(_PAST_SHORT_SECONDS)
    assert await ledger.write_asleep(slept, cause="recovered", unless_ending=True) is ActOutcome.WRITTEN
    assert await ledger.remove_ended(removed, disks_removed=False, unless_ending=True) is ActOutcome.WRITTEN


async def a_live_entry_beside_a_passed_one_keeps_the_row_ending(store: LedgerStore) -> None:
    ledger = _ledger(store)
    row = await _running(ledger, "one-live")
    assert await ledger.begin_end(row, token=_token(), timeout_seconds=_SHORT_SECONDS) is ActOutcome.WRITTEN
    assert await ledger.begin_end(row, token=_token(), timeout_seconds=60) is ActOutcome.WRITTEN
    await asyncio.sleep(_PAST_SHORT_SECONDS)
    assert await ledger.write_asleep(row, cause="recovered", unless_ending=True) is ActOutcome.ENDING
    assert await ledger.remove_ended(row, disks_removed=False, unless_ending=True) is ActOutcome.ENDING


async def the_end_of_one_entry_leaves_another_end_s(store: LedgerStore) -> None:
    ledger = _ledger(store)
    row = await _running(ledger, "two-ends")
    first, later = _token(), _token()
    assert await ledger.begin_end(row, token=first, timeout_seconds=60) is ActOutcome.WRITTEN
    assert await ledger.begin_end(row, token=later, timeout_seconds=60) is ActOutcome.WRITTEN
    assert set(await stored_entries(store, row.id)) == {first, later}
    assert await ledger.end_entry(row.id, later)
    assert list(await stored_entries(store, row.id)) == [first]
    assert await ledger.write_asleep(row, cause="recovered", unless_ending=True) is ActOutcome.ENDING
    assert await ledger.end_entry(row.id, first)
    assert await stored_entries(store, row.id) == {}
    assert await _read(ledger, row.id) == row
    assert not await ledger.end_entry(row.id, first)
    assert await ledger.write_asleep(row, cause="recovered", unless_ending=True) is ActOutcome.WRITTEN


async def a_write_that_takes_the_row_out_of_running_drops_every_entry(store: LedgerStore) -> None:
    ledger = _ledger(store)
    row = await _running(ledger, "dropped")
    tokens = [_token(), _token()]
    for token in tokens:
        assert await ledger.begin_end(row, token=token, timeout_seconds=60) is ActOutcome.WRITTEN
    assert await ledger.write_asleep(row, cause="sleep") is ActOutcome.WRITTEN
    assert await stored_entries(store, row.id) == {}
    asleep = await _read(ledger, row.id)
    assert (asleep.state, asleep.state_cause) == ("asleep", "sleep")
    for token in tokens:
        assert not await ledger.end_entry(row.id, token)


async def a_session_brought_up_again_carries_no_entry_of_its_last_end(store: LedgerStore) -> None:
    ledger = _ledger(store)
    ended = await _running(ledger, "again")
    await ledger.begin_end(ended, token=_token(), timeout_seconds=60)
    await ledger.write_asleep(ended, cause="sleep")
    claim = _claim()
    await ledger.take_for_create(a_creating_row("again"), claim)
    await ledger.write_running(ended, claim, updated_at=_stamp())
    again = await _read(ledger, ended.id)
    assert await ledger.begin_end(ended, token=_token(), timeout_seconds=60) is ActOutcome.CHANGED
    assert await stored_entries(store, ended.id) == {}
    assert await ledger.write_asleep(again, cause="recovered", unless_ending=True) is ActOutcome.WRITTEN


async def an_end_of_a_row_that_is_not_running_is_not_begun_and_names_what_it_found(store: LedgerStore) -> None:
    ledger = _ledger(store)
    asleep = await _asleep(ledger, "asleep")
    assert await ledger.begin_end(asleep, token=_token(), timeout_seconds=60) is ActOutcome.ASLEEP
    assert await _read(ledger, asleep.id) == asleep
    assert await stored_entries(store, asleep.id) == {}
    creating = await _creating(ledger, "creating", _claim())
    assert await ledger.begin_end(creating, token=_token(), timeout_seconds=60) is ActOutcome.CREATING
    assert await stored_entries(store, creating.id) == {}
    gone = a_creating_row("gone")
    assert await ledger.begin_end(gone, token=_token(), timeout_seconds=60) is ActOutcome.GONE
    assert await ledger.read_row(gone.id) is None


async def an_end_that_goes_by_the_expiry_is_not_begun_once_it_moved(store: LedgerStore) -> None:
    ledger = _ledger(store)
    read = await _running(ledger, "moved")
    assert await ledger.touch(read, expires_at="2030-01-01T00:00:00+00:00") is ActOutcome.WRITTEN
    begun = await ledger.begin_end(read, token=_token(), timeout_seconds=60, unless_moved=True)
    assert begun is ActOutcome.CHANGED
    assert await stored_entries(store, read.id) == {}
    assert await ledger.begin_end(read, token=_token(), timeout_seconds=60) is ActOutcome.WRITTEN
    again = await _read(ledger, read.id)
    assert await ledger.begin_end(again, token=_token(), timeout_seconds=60, unless_moved=True) is ActOutcome.WRITTEN


async def the_end_of_an_entry_on_a_gone_row_writes_nothing(store: LedgerStore) -> None:
    ledger = _ledger(store)
    row = await _running(ledger, "gone-entry")
    token = _token()
    assert await ledger.begin_end(row, token=token, timeout_seconds=60) is ActOutcome.WRITTEN
    assert await ledger.remove_ended(row, disks_removed=False) is ActOutcome.WRITTEN
    assert not await ledger.end_entry(row.id, token)
    assert await ledger.read_row(row.id) is None
    async with store.client() as redis:
        assert not await cast("Any", redis.exists(store.key("session", row.id)))


# -- the kept disks' removal ---------------------------------------------------


async def the_kept_entry_is_cleared_where_no_row_holds_the_key(store: LedgerStore) -> None:
    ledger = _ledger(store)
    await ledger.remove_ended(await _running(ledger, "clear"), disks_removed=False)
    for _ in range(2):
        assert await ledger.clear_kept_disks("clear") is None
        assert not await _kept(store, "clear")


async def the_kept_entry_stays_where_a_row_holds_the_key_and_the_holder_is_named(store: LedgerStore) -> None:
    ledger = _ledger(store)
    await ledger.remove_ended(await _running(ledger, "adopted"), disks_removed=False)
    row = a_creating_row("adopted")
    await ledger.take_for_create(row, _claim())
    assert await ledger.clear_kept_disks("adopted") == row.id
    assert await _kept(store, "adopted")


LEDGER_CASES: tuple[Callable[[LedgerStore], Awaitable[None]], ...] = (
    a_create_on_a_free_key_writes_its_creating_row_its_index_entry_and_its_claim,
    two_creates_on_one_free_key_leave_one_row,
    a_create_over_a_creating_row_is_held_whether_its_claim_is_live_or_lapsed,
    a_create_is_in_flight_while_its_row_is_creating_under_a_live_claim,
    a_create_over_a_running_row_is_held_and_changes_nothing,
    a_persistent_create_over_kept_disks_adopts_them_and_leaves_their_entry,
    an_ephemeral_create_over_kept_disks_is_refused_and_writes_nothing,
    a_wake_takes_the_asleep_row_keeps_its_spec_and_records_its_disks_kept,
    an_ephemeral_create_over_an_asleep_row_is_refused_before_the_take,
    two_wakes_of_one_asleep_row_take_it_once,
    a_renewal_moves_the_claim_s_end_and_nothing_else,
    a_first_create_records_its_disks_kept_and_renews_its_claim,
    a_running_write_stores_the_row_whole_at_its_stamp_ends_the_claim_and_clears_the_kept_entry,
    a_wake_s_running_write_replaces_the_spec_and_clears_the_kept_entry,
    a_wake_s_limb_puts_the_row_back_asleep_as_it_was_and_clears_the_kept_entry,
    a_new_row_s_limb_removes_the_row_and_leaves_the_kept_entry_as_it_stands,
    a_claimant_that_removed_the_disks_clears_the_kept_entry_with_the_row,
    no_write_of_a_stranger_s_claim_changes_anything,
    no_write_of_a_claim_that_ended_changes_anything,
    a_lapsed_claim_is_taken_once_and_its_former_holder_writes_nothing,
    a_live_claim_is_not_taken,
    a_silent_claim_nobody_took_is_still_its_holder_s,
    a_claim_its_holder_lapses_is_taken_at_once_and_a_stranger_s_lapse_changes_nothing,
    a_row_that_is_gone_or_no_longer_creating_has_no_claim_to_take,
    a_touch_writes_the_expiry_alone,
    a_touch_moves_the_expiry_later_alone,
    a_touch_of_a_gone_row_writes_no_row_back,
    a_touch_by_a_ttl_the_row_no_longer_has_writes_nothing,
    a_sleep_of_a_running_row_writes_its_cause_and_leaves_its_provider_ref,
    a_sleep_s_write_on_a_row_that_is_not_running_names_what_it_found,
    an_ended_row_is_removed_and_its_kept_entry_follows_its_disks,
    a_destroy_s_write_on_a_creating_or_gone_row_changes_nothing,
    a_write_on_the_row_as_read_passes_a_touch_and_refuses_a_row_brought_up_again,
    an_end_begun_holds_its_entry_against_the_writes_that_heed_it_alone,
    an_end_begun_writes_its_own_entry_to_its_instant,
    the_entries_of_an_end_pass_by_themselves,
    a_live_entry_beside_a_passed_one_keeps_the_row_ending,
    the_end_of_one_entry_leaves_another_end_s,
    a_write_that_takes_the_row_out_of_running_drops_every_entry,
    a_session_brought_up_again_carries_no_entry_of_its_last_end,
    an_end_of_a_row_that_is_not_running_is_not_begun_and_names_what_it_found,
    an_end_that_goes_by_the_expiry_is_not_begun_once_it_moved,
    the_end_of_an_entry_on_a_gone_row_writes_nothing,
    the_kept_entry_is_cleared_where_no_row_holds_the_key,
    the_kept_entry_stays_where_a_row_holds_the_key_and_the_holder_is_named,
)
