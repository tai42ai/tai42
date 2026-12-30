"""The environment ledger's cases, each driven against a :class:`LedgerStore` on whichever Redis the caller binds.

One case per outcome of each script: a use of a key in each state, the take of a free key and of a
``ready`` row nobody used since it was read, and the claimant's writes, its own and a stranger's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast

from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.environment_ledger import EnvironmentLedger, EnvironmentRow, EnvironmentUseOutcome
from tai42_kit.sandbox.ledger import LedgerStore
from tai42_kit.sandbox.provider_seam import ReadyEnvironment

_KEY = "sha256:env"
_MADE = ReadyEnvironment(mount="/opt/tai-env", provider_ref={"volume": "env-1", "sizes": [1, 2]})
_SHORT_SECONDS = 0.05
_PAST_SHORT_SECONDS = 0.15


def _ledger(store: LedgerStore) -> EnvironmentLedger:
    return EnvironmentLedger(store, now=lambda: datetime.now(UTC))


def _claim() -> Claim:
    return Claim.new(60)


async def _row(ledger: EnvironmentLedger) -> EnvironmentRow:
    [row] = await ledger.list_rows()
    return row


async def _ready(ledger: EnvironmentLedger) -> EnvironmentRow:
    claim = _claim()
    assert await ledger.take_free(_KEY, claim)
    assert await ledger.write_ready(_KEY, claim, environment=_MADE)
    return await _row(ledger)


async def a_free_key_is_taken_once_and_leaves_a_preparing_row(store: LedgerStore) -> None:
    ledger = _ledger(store)
    claims = [_claim(), _claim()]
    assert (await ledger.use(_KEY)).outcome is EnvironmentUseOutcome.FREE
    taken = await asyncio.gather(*(ledger.take_free(_KEY, claim) for claim in claims))
    assert sorted(taken) == [False, True]
    row = await _row(ledger)
    assert (row.cache_key, row.state, row.environment, row.last_used_at) == (_KEY, "preparing", None, None)
    assert row.claim == claims[taken.index(True)].token
    assert row.claim_until is not None


async def a_use_of_a_claimed_key_writes_nothing(store: LedgerStore) -> None:
    ledger = _ledger(store)
    await ledger.take_free(_KEY, _claim())
    before = await _row(ledger)
    used = await ledger.use(_KEY)
    assert (used.outcome, used.environment, used.last_used_at) == (EnvironmentUseOutcome.CLAIMED, None, None)
    assert await _row(ledger) == before


async def a_use_of_a_ready_row_returns_what_its_prepare_made_and_moves_its_last_use(store: LedgerStore) -> None:
    ledger = _ledger(store)
    before = await _ready(ledger)
    used = await ledger.use(_KEY)
    assert (used.outcome, used.environment) == (EnvironmentUseOutcome.READY, _MADE)
    after = await _row(ledger)
    assert before.last_used_at is not None
    assert after.last_used_at is not None
    assert used.last_used_at == after.last_used_at
    assert datetime.fromisoformat(after.last_used_at) > datetime.fromisoformat(before.last_used_at)
    assert after == replace(before, last_used_at=after.last_used_at)


async def a_use_of_an_absent_key_writes_no_row(store: LedgerStore) -> None:
    ledger = _ledger(store)
    used = await ledger.use(_KEY)
    assert (used.outcome, used.environment, used.last_used_at) == (EnvironmentUseOutcome.FREE, None, None)
    assert await ledger.list_rows() == []


async def a_lapsed_claim_leaves_the_key_free_and_its_former_holder_writes_nothing(store: LedgerStore) -> None:
    ledger, former, claim = _ledger(store), Claim.new(_SHORT_SECONDS), _claim()
    await ledger.take_free(_KEY, former)
    await asyncio.sleep(_PAST_SHORT_SECONDS)
    assert (await ledger.use(_KEY)).outcome is EnvironmentUseOutcome.FREE
    assert not await ledger.take_unused(_KEY, claim, last_used_at="2020-01-01T00:00:00+00:00")
    assert await ledger.take_free(_KEY, claim)
    assert not await ledger.renew(_KEY, former)
    assert not await ledger.write_ready(_KEY, former, environment=_MADE)
    assert not await ledger.remove_claimed(_KEY, former)
    assert (await _row(ledger)).claim == claim.token


async def a_ready_row_is_not_free(store: LedgerStore) -> None:
    ledger = _ledger(store)
    ready = await _ready(ledger)
    assert not await ledger.take_free(_KEY, _claim())
    assert await _row(ledger) == ready


async def a_ready_row_unused_since_its_read_is_taken_once(store: LedgerStore) -> None:
    ledger = _ledger(store)
    ready = await _ready(ledger)
    assert ready.last_used_at is not None
    claims = [_claim(), _claim()]
    taken = await asyncio.gather(
        *(ledger.take_unused(_KEY, claim, last_used_at=ready.last_used_at) for claim in claims)
    )
    assert sorted(taken) == [False, True]
    row = await _row(ledger)
    assert (row.state, row.environment, row.last_used_at) == ("preparing", None, None)
    assert row.claim == claims[taken.index(True)].token
    assert (await ledger.use(_KEY)).outcome is EnvironmentUseOutcome.CLAIMED


async def a_ready_row_used_since_its_read_is_not_taken(store: LedgerStore) -> None:
    ledger = _ledger(store)
    ready = await _ready(ledger)
    assert ready.last_used_at is not None
    await ledger.use(_KEY)
    used = await _row(ledger)
    assert not await ledger.take_unused(_KEY, _claim(), last_used_at=ready.last_used_at)
    assert await _row(ledger) == used


async def an_absent_key_has_no_ready_row_to_take(store: LedgerStore) -> None:
    ledger = _ledger(store)
    assert not await ledger.take_unused(_KEY, _claim(), last_used_at="2020-01-01T00:00:00+00:00")
    assert await ledger.list_rows() == []


async def a_renewal_moves_the_claim_s_end_and_nothing_else(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    await ledger.take_free(_KEY, claim)
    before = await _row(ledger)
    await asyncio.sleep(0.02)
    assert await ledger.renew(_KEY, claim)
    after = await _row(ledger)
    assert before.claim_until is not None
    assert after.claim_until is not None
    assert after.claim_until > before.claim_until
    assert after == replace(before, claim_until=after.claim_until)


async def a_ready_write_stores_what_the_prepare_made_and_ends_the_claim(store: LedgerStore) -> None:
    ledger = _ledger(store)
    ready = await _ready(ledger)
    assert (ready.state, ready.environment, ready.claim, ready.claim_until) == ("ready", _MADE, None, None)
    assert ready.last_used_at is not None


async def a_claimant_s_removal_leaves_no_row(store: LedgerStore) -> None:
    ledger, claim = _ledger(store), _claim()
    await ledger.take_free(_KEY, claim)
    assert await ledger.remove_claimed(_KEY, claim)
    async with store.client() as redis:
        assert await cast("Any", redis.smembers(store.key("envs"))) == set()
    assert not await ledger.renew(_KEY, claim)
    assert not await ledger.remove_claimed(_KEY, claim)


async def no_write_of_a_stranger_s_claim_changes_anything(store: LedgerStore) -> None:
    ledger, claim, stranger = _ledger(store), _claim(), _claim()
    await ledger.take_free(_KEY, claim)
    before = await _row(ledger)
    assert not await ledger.renew(_KEY, stranger)
    assert not await ledger.write_ready(_KEY, stranger, environment=_MADE)
    assert not await ledger.remove_claimed(_KEY, stranger)
    assert await _row(ledger) == before


ENVIRONMENT_LEDGER_CASES: tuple[Callable[[LedgerStore], Awaitable[None]], ...] = (
    a_free_key_is_taken_once_and_leaves_a_preparing_row,
    a_use_of_a_claimed_key_writes_nothing,
    a_use_of_a_ready_row_returns_what_its_prepare_made_and_moves_its_last_use,
    a_use_of_an_absent_key_writes_no_row,
    a_lapsed_claim_leaves_the_key_free_and_its_former_holder_writes_nothing,
    a_ready_row_is_not_free,
    a_ready_row_unused_since_its_read_is_taken_once,
    a_ready_row_used_since_its_read_is_not_taken,
    an_absent_key_has_no_ready_row_to_take,
    a_renewal_moves_the_claim_s_end_and_nothing_else,
    a_ready_write_stores_what_the_prepare_made_and_ends_the_claim,
    a_claimant_s_removal_leaves_no_row,
    no_write_of_a_stranger_s_claim_changes_anything,
)
