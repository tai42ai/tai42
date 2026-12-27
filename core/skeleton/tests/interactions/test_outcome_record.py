"""A waiting-outcome record: its stored fields, and its one write per run."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states import SubjectCandidates

from tai42_skeleton.interactions.store import InteractionStore, records
from tai42_skeleton.utils.finite_json import NonFiniteNumberError


def _mapping(result: object) -> dict[str, str]:
    return records._outcome_mapping("cmp-1", "finished", result, {}, 1, "int-1", None)


def test_an_outcome_result_is_stored_as_json() -> None:
    assert _mapping({"value": 2.5})["result"] == '{"value": 2.5}'


def test_an_outcome_result_holding_a_non_finite_float_is_refused() -> None:
    with pytest.raises(NonFiniteNumberError, match=r"^the outcome of run 'cmp-1' holds a number JSON cannot carry"):
        _mapping({"value": float("-inf")})


_SUBJECT = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "p-1"})
_RETENTION = 3600


async def _store_end(store: InteractionStore, r: Any, *, interaction_id: str = "int-1") -> None:
    await store.add_outcome(
        r,
        completion_id="cmp-1",
        interaction_id=interaction_id,
        status="failed",
        result="gone",
        candidates=_SUBJECT,
        retention_ttl=_RETENTION,
    )


async def test_an_end_already_collected_is_not_stored_again(fake_redis: Any) -> None:
    store = InteractionStore("t:")
    await _store_end(store, fake_redis)
    assert await store.claim_outcome(fake_redis, "cmp-1") is not None

    await _store_end(store, fake_redis, interaction_id="int-2")

    assert await store.claim_outcome(fake_redis, "cmp-1") is None
    assert await fake_redis.smembers(store.subject_parks_key("agent", "a", "person", "p-1")) == set()
    assert await fake_redis.zcard(store.outcome_retention_index_key) == 0
    assert await fake_redis.zcard(store.open_caller_key) == 0


async def test_a_second_write_still_ends_the_running_membership_of_its_question(fake_redis: Any) -> None:
    store = InteractionStore("t:")
    parks = store.subject_parks_key("agent", "a", "person", "p-1")
    await _store_end(store, fake_redis)
    await store.claim_outcome(fake_redis, "cmp-1")
    await fake_redis.sadd(parks, "int-2")

    await _store_end(store, fake_redis, interaction_id="int-2")

    assert await fake_redis.smembers(parks) == set()


async def test_the_mark_of_a_stored_end_outlives_every_record_that_could_deliver_it_again(fake_redis: Any) -> None:
    store = InteractionStore("t:")
    await _store_end(store, fake_redis)

    longest = max(records.CONTINUATION_DUE_TTL_HORIZONS, records.KILL_DUE_TTL_HORIZONS) * _RETENTION
    assert await fake_redis.ttl(store.outcome_stored_key("cmp-1")) >= longest
