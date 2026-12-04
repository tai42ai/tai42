"""The Twilio :class:`CorrelationStore` over the plugin-owned pending/seen keys.

Conformance for the contract port — a NX reserve, a non-destructive peek, and an
idempotent release round-trip on the fake redis, the one-pending-per-pair guarantee
the NX enforces — plus the ``reserve_pending``/``release_pending`` deliver-path front
door and the ``MessageSid`` delivery guard.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.channels import ChannelDeliveryError, Correlation
from tai42_contract.interactions.models import AnswerMismatchPolicy, AnswerWording, Wording
from tai42_kit.conversations.inbound_delivery import DeliveryInFlightError

from tai42_channel_twilio.correlation import (
    PendingQuestionExistsError,
    claim_delivery,
    correlation_key,
    release_pending,
    reserve_pending,
    settle_delivery,
    twilio_correlation_store,
)

from .conftest import FakeRedis

pytestmark = pytest.mark.usefixtures("twilio_env")

_TWILIO = "+15550000001"
_HUMAN = "+15550000002"
_KEY = correlation_key(_TWILIO, _HUMAN)
_REDIS_KEY = f"channel:twilio:pending:{_KEY}"
_CALLBACK = "https://app.example/api/interactions/callback/ticket-1"


def _deadline(seconds: float = 300) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _entry(callback_url: str = _CALLBACK, interaction_id: str = "int-1") -> Correlation:
    return Correlation(callback_url=callback_url, interaction_id=interaction_id, ttl_deadline=_deadline())


# -- the contract port: set (NX) / get (peek) / release (idempotent) -------------


@pytest.mark.parametrize("ttl", [0, -5])
async def test_non_positive_ttl_raises(fake_redis: FakeRedis, ttl: int):
    with pytest.raises(ValueError, match="TTL must be positive"):
        await twilio_correlation_store.set_correlation(_KEY, _entry(), ttl_seconds=ttl)
    assert fake_redis.store == {}


async def test_set_get_round_trip(fake_redis: FakeRedis):
    entry = _entry(interaction_id="int-9")
    assert await twilio_correlation_store.set_correlation(_KEY, entry, ttl_seconds=300) is True

    got = await twilio_correlation_store.get_correlation(_KEY)
    assert got is not None
    assert got.callback_url == _CALLBACK
    assert got.interaction_id == "int-9"
    # The peek is non-destructive: the reservation survives for a second read.
    assert await twilio_correlation_store.get_correlation(_KEY) is not None


async def test_get_unknown_returns_none(fake_redis: FakeRedis):
    assert await twilio_correlation_store.get_correlation(_KEY) is None


async def test_set_is_nx_one_pending_per_pair(fake_redis: FakeRedis):
    first = await twilio_correlation_store.set_correlation(_KEY, _entry(interaction_id="first"), ttl_seconds=300)
    assert first is True
    # A second reserve on the held pair is refused — never a blind overwrite.
    second = await twilio_correlation_store.set_correlation(_KEY, _entry(interaction_id="second"), ttl_seconds=300)
    assert second is False
    held = await twilio_correlation_store.get_correlation(_KEY)
    assert held is not None
    assert held.interaction_id == "first"


async def test_release_frees_the_pair_and_is_idempotent(fake_redis: FakeRedis):
    await twilio_correlation_store.set_correlation(_KEY, _entry(), ttl_seconds=300)
    await twilio_correlation_store.release_correlation(_KEY)
    assert not fake_redis.store
    # A second release on the now-free pair is a no-op, never an error, and the pair
    # can be reserved again.
    await twilio_correlation_store.release_correlation(_KEY)
    assert await twilio_correlation_store.set_correlation(_KEY, _entry(), ttl_seconds=300) is True


# -- the deliver-path front door: reserve_pending / release_pending --------------


async def test_reserve_stores_the_correlation_record(fake_redis: FakeRedis):
    timeout_at = _deadline()
    await reserve_pending(
        _TWILIO, _HUMAN, _CALLBACK, "int-42", timeout_at, on_mismatch=AnswerMismatchPolicy.RETRY, wording=None
    )

    got = await twilio_correlation_store.get_correlation(_KEY)
    assert got is not None
    assert got.callback_url == _CALLBACK
    assert got.interaction_id == "int-42"  # the interaction id is stored (additive)


async def test_reserve_carries_on_mismatch_and_wording_onto_the_record(fake_redis: FakeRedis):
    # The deliver path copies the ask's digression policy and per-send wording onto the
    # parked record, so the shared answer ladder draws the caller's refusal sentence and
    # honours the policy when a typed reply is rejected. Both survive the store's
    # JSON dump/validate round-trip.
    wording = Wording(answer=AnswerWording(rejected="Please answer yes or no. {reason}"))
    await reserve_pending(
        _TWILIO, _HUMAN, _CALLBACK, "int-1", _deadline(), on_mismatch=AnswerMismatchPolicy.BRIDGE, wording=wording
    )

    got = await twilio_correlation_store.get_correlation(_KEY)
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert got.wording is not None
    assert got.wording.answer is not None
    assert got.wording.answer.rejected == "Please answer yes or no. {reason}"


async def test_reserve_without_wording_stores_the_default_policy_and_no_wording(fake_redis: FakeRedis):
    await reserve_pending(
        _TWILIO, _HUMAN, _CALLBACK, "int-1", _deadline(), on_mismatch=AnswerMismatchPolicy.RETRY, wording=None
    )

    got = await twilio_correlation_store.get_correlation(_KEY)
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.RETRY
    assert got.wording is None


async def test_reservation_ttl_is_remaining_budget(fake_redis: FakeRedis):
    before = datetime.now(UTC)
    timeout_at = _deadline(120)
    await reserve_pending(
        _TWILIO, _HUMAN, _CALLBACK, "int-1", timeout_at, on_mismatch=AnswerMismatchPolicy.RETRY, wording=None
    )
    after = datetime.now(UTC)

    ttl = fake_redis.ttls[_REDIS_KEY]
    assert math.ceil((timeout_at - after).total_seconds()) <= ttl <= math.ceil((timeout_at - before).total_seconds())


async def test_double_reserve_rejected(fake_redis: FakeRedis):
    await reserve_pending(
        _TWILIO, _HUMAN, _CALLBACK, "int-1", _deadline(), on_mismatch=AnswerMismatchPolicy.RETRY, wording=None
    )

    with pytest.raises(PendingQuestionExistsError, match="already pending"):
        await reserve_pending(
            _TWILIO,
            _HUMAN,
            "https://app.example/other",
            "int-2",
            _deadline(),
            on_mismatch=AnswerMismatchPolicy.RETRY,
            wording=None,
        )


async def test_reserve_past_deadline_raises_and_stores_nothing(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="already passed"):
        await reserve_pending(
            _TWILIO, _HUMAN, _CALLBACK, "int-1", _deadline(-1), on_mismatch=AnswerMismatchPolicy.RETRY, wording=None
        )

    assert not fake_redis.store  # nothing reserved for an expired budget


async def test_release_pending_frees_the_pair(fake_redis: FakeRedis):
    await reserve_pending(
        _TWILIO, _HUMAN, _CALLBACK, "int-1", _deadline(), on_mismatch=AnswerMismatchPolicy.RETRY, wording=None
    )
    await release_pending(_TWILIO, _HUMAN)

    # Freed — a fresh reservation for the pair succeeds.
    await reserve_pending(
        _TWILIO,
        _HUMAN,
        "https://app.example/next",
        "int-2",
        _deadline(),
        on_mismatch=AnswerMismatchPolicy.RETRY,
        wording=None,
    )


# -- the MessageSid delivery guard (upstream replay guard) -----------------------


async def test_a_claimed_sid_is_in_flight_then_done_for_the_dedupe_ttl(fake_redis: FakeRedis):
    claim = await claim_delivery("SM123")
    assert claim is not None
    with pytest.raises(DeliveryInFlightError):
        await claim_delivery("SM123")

    async with settle_delivery(claim):
        pass

    assert await claim_delivery("SM123") is None
    assert fake_redis.store["channel:twilio:seen:SM123"] == "done"
    assert fake_redis.ttls["channel:twilio:seen:SM123"] == 172_800


async def test_a_failed_sid_releases_its_claim_for_the_redelivery(fake_redis: FakeRedis):
    claim = await claim_delivery("SM123")
    assert claim is not None
    with pytest.raises(RuntimeError):
        async with settle_delivery(claim):
            raise RuntimeError("handling failed")

    assert await claim_delivery("SM123") is not None


async def test_missing_redis_url_raises_on_every_store_function(fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_REDIS_URL")
    reset_all_settings()

    for call in (
        twilio_correlation_store.set_correlation(_KEY, _entry(), ttl_seconds=300),
        twilio_correlation_store.get_correlation(_KEY),
        twilio_correlation_store.release_correlation(_KEY),
        reserve_pending(
            _TWILIO, _HUMAN, _CALLBACK, "int-1", _deadline(), on_mismatch=AnswerMismatchPolicy.RETRY, wording=None
        ),
        release_pending(_TWILIO, _HUMAN),
        claim_delivery("SM123"),
    ):
        with pytest.raises(ValueError, match="CHANNEL_TWILIO_REDIS_URL"):
            await call


async def test_release_pending_for_drops_the_pair_only_for_its_own_ask(fake_redis: FakeRedis):
    from tai42_channel_twilio.correlation import release_pending_for

    await reserve_pending(
        _TWILIO, _HUMAN, _CALLBACK, "int-A", _deadline(), on_mismatch=AnswerMismatchPolicy.RETRY, wording=None
    )

    # A different ask's id leaves the hold in place.
    assert await release_pending_for(_TWILIO, _HUMAN, "int-X") is False
    assert _REDIS_KEY in fake_redis.store
    # The holding ask's id releases it.
    assert await release_pending_for(_TWILIO, _HUMAN, "int-A") is True
    assert _REDIS_KEY not in fake_redis.store
    # Nothing held: a no-op.
    assert await release_pending_for(_TWILIO, _HUMAN, "int-A") is False
