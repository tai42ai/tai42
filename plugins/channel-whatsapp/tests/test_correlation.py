"""The WhatsApp correlation store — the contract port + the adapter-private rich
record (options/schema/question/rejections), plus the inbound claim and the
known-contact marker.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.channels import ChannelDeliveryError, Correlation
from tai42_contract.interactions.models import AnswerMismatchPolicy, AnswerWording, FormWording, Wording
from tai42_kit.conversations.inbound_claim import DeliveryInFlightError
from tai42_kit.conversations.pending_reply import PendingReplyExistsError
from tai42_kit.settings import NotConfiguredError, reset_all_settings

from tai42_channel_whatsapp.connection import SendingNumber, WhatsAppConnectionOwn
from tai42_channel_whatsapp.correlation import (
    PendingQuestion,
    bump_rejections,
    claim_delivery,
    correlation_key,
    is_known_contact,
    mark_known_contact,
    peek_pending,
    release_pending,
    reserve_pending,
    settle_delivery,
    whatsapp_correlation_store,
)

from .conftest import FakeRedis

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_PNID = "10000000000001"
_WA = "15559990001"
_OKEY = correlation_key(_PNID, _WA)
_KEY = f"channel:whatsapp:pending:{_OKEY}"
_CALLBACK = "https://app.example/api/interactions/callback/ticket-1"


def _deadline(seconds: float = 300) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _corr(callback_url: str = _CALLBACK, interaction_id: str = "int-1") -> Correlation:
    return Correlation(callback_url=callback_url, interaction_id=interaction_id, ttl_deadline=_deadline())


# -- the contract port: set (NX) / get (peek, port fields) / release -------------


async def test_port_set_get_round_trips_port_fields(fake_redis: FakeRedis):
    stored = await whatsapp_correlation_store.set_correlation(_OKEY, _corr(interaction_id="int-9"), ttl_seconds=300)
    assert stored is True
    got = await whatsapp_correlation_store.get_correlation(_OKEY)
    assert got is not None
    assert got.callback_url == _CALLBACK
    assert got.interaction_id == "int-9"
    # Non-destructive peek: the reservation survives.
    assert await whatsapp_correlation_store.get_correlation(_OKEY) is not None


async def test_port_get_unknown_returns_none(fake_redis: FakeRedis):
    assert await whatsapp_correlation_store.get_correlation(_OKEY) is None


@pytest.mark.parametrize("ttl", [0, -5])
async def test_port_non_positive_ttl_raises(fake_redis: FakeRedis, ttl: int):
    with pytest.raises(ValueError, match="TTL must be positive"):
        await whatsapp_correlation_store.set_correlation(_OKEY, _corr(), ttl_seconds=ttl)
    assert fake_redis.store == {}


async def test_port_set_is_nx_one_pending_per_pair(fake_redis: FakeRedis):
    first = await whatsapp_correlation_store.set_correlation(_OKEY, _corr(interaction_id="first"), ttl_seconds=300)
    assert first is True
    second = await whatsapp_correlation_store.set_correlation(_OKEY, _corr(interaction_id="second"), ttl_seconds=300)
    assert second is False
    held = await whatsapp_correlation_store.get_correlation(_OKEY)
    assert held is not None
    assert held.interaction_id == "first"


async def test_port_release_is_idempotent(fake_redis: FakeRedis):
    await whatsapp_correlation_store.set_correlation(_OKEY, _corr(), ttl_seconds=300)
    await whatsapp_correlation_store.release_correlation(_OKEY)
    assert not fake_redis.store
    await whatsapp_correlation_store.release_correlation(_OKEY)  # no-op, never an error


async def test_set_correlation_carries_on_mismatch_and_wording(fake_redis: FakeRedis):
    # The conformance set_correlation copies the digression policy and per-send wording from the
    # Correlation it is handed, and get_correlation reads them back onto the Correlation.
    entry = Correlation(
        callback_url=_CALLBACK,
        interaction_id="int-9",
        ttl_deadline=_deadline(),
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
        wording=Wording(answer=AnswerWording(rejected="Try again: {reason}")),
    )
    await whatsapp_correlation_store.set_correlation(_OKEY, entry, ttl_seconds=300)

    got = await whatsapp_correlation_store.get_correlation(_OKEY)
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert got.wording is not None
    assert got.wording.answer is not None
    assert got.wording.answer.rejected == "Try again: {reason}"


async def test_set_correlation_defaults_retry_and_no_wording(fake_redis: FakeRedis):
    # A port caller that set neither keeps the safe default policy and carries no wording.
    await whatsapp_correlation_store.set_correlation(_OKEY, _corr(), ttl_seconds=300)

    got = await whatsapp_correlation_store.get_correlation(_OKEY)
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.RETRY
    assert got.wording is None


async def test_reserve_round_trips_on_mismatch_and_the_whole_wording(fake_redis: FakeRedis):
    # The deliver-path reserve copies the ask's digression policy and the whole wording catalogue;
    # get_correlation reads both back, so the shared ladder honours the policy and the refusal
    # sentence off the stored record.
    wording = Wording(
        form=FormWording(open="Begin", title="Details", submit="Send"),
        answer=AnswerWording(rejected="Nope: {reason}"),
    )
    await reserve_pending(
        _PNID,
        _WA,
        _CALLBACK,
        _deadline(),
        interaction_id="int-9",
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
        wording=wording,
    )

    peeked = await peek_pending(_PNID, _WA)
    assert peeked is not None
    assert peeked.correlation.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert peeked.correlation.wording == wording

    got = await whatsapp_correlation_store.get_correlation(_OKEY)
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert got.wording == wording


async def test_ladder_peek_reads_the_rich_reserve_record(fake_redis: FakeRedis):
    # The ladder's port get projects the SAME record reserve_pending wrote down to the
    # three port fields, so a form ask reserved with schema is still forwardable.
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    await reserve_pending(_PNID, _WA, _CALLBACK, _deadline(), interaction_id="int-9", schema=schema, question="Q?")
    got = await whatsapp_correlation_store.get_correlation(_OKEY)
    assert got is not None
    assert got.callback_url == _CALLBACK
    assert got.interaction_id == "int-9"


# -- the deliver-path front door + adapter-private rich peek ---------------------


async def test_reserve_peek_round_trip(fake_redis: FakeRedis):
    timeout_at = _deadline()
    await reserve_pending(_PNID, _WA, _CALLBACK, timeout_at, interaction_id="int-1")

    peeked = await peek_pending(_PNID, _WA)

    assert peeked is not None
    assert peeked.correlation.callback_url == _CALLBACK
    assert peeked.correlation.interaction_id == "int-1"
    # A peek is non-destructive — the record survives a second read.
    assert await peek_pending(_PNID, _WA) is not None


async def test_reservation_ttl_is_remaining_budget(fake_redis: FakeRedis):
    before = datetime.now(UTC)
    timeout_at = _deadline(120)
    await reserve_pending(_PNID, _WA, _CALLBACK, timeout_at, interaction_id="int-1")
    after = datetime.now(UTC)

    ttl = fake_redis.ttls[_KEY]
    assert math.ceil((timeout_at - after).total_seconds()) <= ttl <= math.ceil((timeout_at - before).total_seconds())


async def test_double_reserve_rejected(fake_redis: FakeRedis):
    await reserve_pending(_PNID, _WA, _CALLBACK, _deadline(), interaction_id="int-1")

    with pytest.raises(PendingReplyExistsError, match="already pending"):
        await reserve_pending(_PNID, _WA, "https://app.example/other", _deadline(), interaction_id="int-2")


async def test_reserve_past_deadline_raises_and_stores_nothing(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="already passed"):
        await reserve_pending(_PNID, _WA, _CALLBACK, _deadline(-1), interaction_id="int-1")

    assert not fake_redis.store  # nothing reserved for an expired budget


async def test_release_frees_the_pair(fake_redis: FakeRedis):
    await reserve_pending(_PNID, _WA, _CALLBACK, _deadline(), interaction_id="int-1")
    await release_pending(_PNID, _WA)

    await reserve_pending(_PNID, _WA, "https://app.example/next", _deadline(), interaction_id="int-2")


async def test_select_pending_round_trips_options_and_interaction_id(fake_redis: FakeRedis):
    timeout_at = _deadline()
    await reserve_pending(_PNID, _WA, _CALLBACK, timeout_at, options=["staging", "production"], interaction_id="int-9")

    peeked = await peek_pending(_PNID, _WA)

    assert peeked == PendingQuestion(
        correlation=Correlation(callback_url=_CALLBACK, interaction_id="int-9", ttl_deadline=timeout_at),
        options=["staging", "production"],
    )


async def test_text_pending_has_no_options_or_schema(fake_redis: FakeRedis):
    await reserve_pending(_PNID, _WA, _CALLBACK, _deadline(), interaction_id="int-1")

    peeked = await peek_pending(_PNID, _WA)

    assert peeked is not None
    assert peeked.options is None
    assert peeked.schema is None


async def test_form_pending_round_trips_schema(fake_redis: FakeRedis):
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    timeout_at = _deadline()
    await reserve_pending(_PNID, _WA, _CALLBACK, timeout_at, interaction_id="int-9", schema=schema, question="Q?")

    peeked = await peek_pending(_PNID, _WA)

    assert peeked == PendingQuestion(
        correlation=Correlation(callback_url=_CALLBACK, interaction_id="int-9", ttl_deadline=timeout_at),
        schema=schema,
        question="Q?",
    )


async def test_form_pending_round_trips_the_per_send_inputs(fake_redis: FakeRedis):
    # The per-send form inputs (the step layout, prefilled values, per-send option lists)
    # are carried on the pending record so a door-rejection re-send reproduces the same
    # Flow — the codec round-trips them, and a counted rejection preserves them.
    schema = {"type": "object", "properties": {"note": {"type": "string"}, "tier": {"type": "string"}}}
    pages = [{"title": "One", "elements": [{"kind": "field", "name": "note"}, {"kind": "field", "name": "tier"}]}]
    values = {"note": "hi"}
    options = {"tier": [{"value": "g", "label": "Gold"}]}
    await reserve_pending(
        _PNID,
        _WA,
        _CALLBACK,
        _deadline(600),
        interaction_id="int-9",
        schema=schema,
        question="Q?",
        form_pages=pages,
        form_values=values,
        form_options=options,
    )

    peeked = await peek_pending(_PNID, _WA)
    assert peeked is not None
    assert peeked.form_pages == pages
    assert peeked.form_values == values
    assert peeked.form_options == options

    # A counted rejection re-encodes the whole record, so the inputs survive it.
    await bump_rejections(_PNID, _WA, peeked)
    after = await peek_pending(_PNID, _WA)
    assert after is not None
    assert after.rejections == 1
    assert (after.form_pages, after.form_values, after.form_options) == (pages, values, options)


async def test_non_form_pending_has_no_form_inputs(fake_redis: FakeRedis):
    await reserve_pending(_PNID, _WA, _CALLBACK, _deadline(), interaction_id="int-1")

    peeked = await peek_pending(_PNID, _WA)

    assert peeked is not None
    assert (peeked.form_pages, peeked.form_values, peeked.form_options) == (None, None, None)
    assert peeked.form_names is None


async def test_form_pending_round_trips_the_payload_label_map(fake_redis: FakeRedis):
    # The payload-label reverse map (completion-payload label → schema key) rides the record
    # so the inbound decode reads it; the codec round-trips it, and a counted rejection preserves it.
    labels = {"Language": "wamid.HBg=/status/4:language", "Count": "a.b=/c/4:d"}
    await reserve_pending(
        _PNID,
        _WA,
        _CALLBACK,
        _deadline(600),
        interaction_id="int-9",
        schema={"type": "object"},
        question="Q?",
        form_names=labels,
    )

    peeked = await peek_pending(_PNID, _WA)
    assert peeked is not None
    assert peeked.form_names == labels

    await bump_rejections(_PNID, _WA, peeked)
    after = await peek_pending(_PNID, _WA)
    assert after is not None
    assert after.form_names == labels


# -- bump_rejections: the in-place counter on the still-held record --------------


async def test_bump_rejections_increments_and_preserves_the_record(fake_redis: FakeRedis):
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    timeout_at = _deadline(600)
    await reserve_pending(_PNID, _WA, _CALLBACK, timeout_at, interaction_id="int-9", schema=schema, question="Q?")
    held = await peek_pending(_PNID, _WA)
    assert held is not None
    assert held.rejections == 0

    before = datetime.now(UTC)
    await bump_rejections(_PNID, _WA, held)
    after = datetime.now(UTC)

    updated = await peek_pending(_PNID, _WA)
    assert updated is not None
    assert updated.rejections == 1
    # Everything else survives, and the TTL stays the remaining budget.
    assert updated.correlation.interaction_id == "int-9"
    assert updated.schema == schema
    assert updated.question == "Q?"
    ttl = fake_redis.ttls[_KEY]
    assert math.ceil((timeout_at - after).total_seconds()) <= ttl <= math.ceil((timeout_at - before).total_seconds())


async def test_bump_rejections_past_deadline_writes_nothing(fake_redis: FakeRedis):
    stale = PendingQuestion(
        correlation=Correlation(
            callback_url=_CALLBACK, interaction_id="int-1", ttl_deadline=datetime.now(UTC) - timedelta(seconds=1)
        )
    )
    await bump_rejections(_PNID, _WA, stale)
    assert not fake_redis.store


# -- the delivery guard, flow-id cache, known-contact marker (unchanged families) ----


async def test_a_claimed_wamid_is_in_flight_then_done_for_the_dedupe_ttl(fake_redis: FakeRedis):
    claim = await claim_delivery("wamid.ABC")
    assert claim is not None
    with pytest.raises(DeliveryInFlightError):
        await claim_delivery("wamid.ABC")

    async with settle_delivery(claim):
        pass

    assert await claim_delivery("wamid.ABC") is None
    assert fake_redis.store["channel:whatsapp:seen:wamid.ABC"] == "done"
    assert fake_redis.ttls["channel:whatsapp:seen:wamid.ABC"] == 172_800


async def test_a_failed_wamid_releases_its_claim_for_the_redelivery(fake_redis: FakeRedis):
    claim = await claim_delivery("wamid.ABC")
    assert claim is not None
    with pytest.raises(RuntimeError):
        async with settle_delivery(claim):
            raise RuntimeError("handling failed")

    assert await claim_delivery("wamid.ABC") is not None


async def test_known_contact_marker_round_trip_uses_window_ttl(fake_redis: FakeRedis, number: SendingNumber):
    assert await is_known_contact(_PNID, _WA) is False

    await mark_known_contact(number, _WA)

    assert await is_known_contact(_PNID, _WA) is True
    assert fake_redis.ttls[f"channel:whatsapp:known-contact:{_PNID}:{_WA}"] == 30 * 86_400


async def test_known_contact_window_zero_writes_nothing(
    fake_redis: FakeRedis, number: SendingNumber, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CHANNEL_WHATSAPP_TEMPLATE_CONTACT_WINDOW_DAYS", "0")
    reset_all_settings()

    await mark_known_contact(number, _WA)

    assert not fake_redis.store  # allowlist-only mode: no marker
    assert await is_known_contact(_PNID, _WA) is False


@pytest.mark.parametrize(("installation", "own"), [(30, 7), (0, 7)])
async def test_a_numbers_own_window_is_the_markers_life(
    fake_redis: FakeRedis, number: SendingNumber, monkeypatch: pytest.MonkeyPatch, installation: int, own: int
):
    monkeypatch.setenv("CHANNEL_WHATSAPP_TEMPLATE_CONTACT_WINDOW_DAYS", str(installation))
    reset_all_settings()
    settings = WhatsAppConnectionOwn.model_validate({"template_contact_window_days": own})

    await mark_known_contact(replace(number, settings=settings), _WA)

    assert fake_redis.ttls[f"channel:whatsapp:known-contact:{_PNID}:{_WA}"] == own * 86_400


async def test_a_numbers_own_window_of_zero_writes_nothing_for_that_number(
    fake_redis: FakeRedis, number: SendingNumber
):
    off = WhatsAppConnectionOwn.model_validate({"template_contact_window_days": 0})

    await mark_known_contact(replace(number, settings=off), _WA)
    await mark_known_contact(replace(number, phone_number_id="20000000000002"), _WA)

    assert await is_known_contact(_PNID, _WA) is False
    assert await is_known_contact("20000000000002", _WA) is True


async def test_missing_redis_url_fails_loudly_through_the_kit_client(
    stub_app, number: SendingNumber, monkeypatch: pytest.MonkeyPatch
):
    # Every record reaches Redis through the kit client, which refuses an unset URL and names the
    # channel's own setting.
    from tai42_kit.clients import client_ctx

    from tai42_channel_whatsapp.endpoint_form_sidecar import get_endpoint_form
    from tai42_channel_whatsapp.flow_form_sidecar import get_cached_flow_form
    from tai42_channel_whatsapp.published_flows import get_cached_flow_id

    monkeypatch.delenv("CHANNEL_WHATSAPP_REDIS_URL")
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    reset_all_settings()
    monkeypatch.setattr(stub_app.clients, "client_ctx", client_ctx)

    question = PendingQuestion(correlation=_corr())
    for call in (
        whatsapp_correlation_store.set_correlation(_OKEY, _corr(), ttl_seconds=300),
        whatsapp_correlation_store.get_correlation(_OKEY),
        whatsapp_correlation_store.release_correlation(_OKEY),
        reserve_pending(_PNID, _WA, _CALLBACK, _deadline(), interaction_id="int-1"),
        release_pending(_PNID, _WA),
        peek_pending(_PNID, _WA),
        bump_rejections(_PNID, _WA, question),
        claim_delivery("wamid.ABC"),
        mark_known_contact(number, _WA),
        is_known_contact(_PNID, _WA),
        get_cached_flow_id("WABA-1", "hash-abc"),
        get_cached_flow_form("hash-abc"),
        get_endpoint_form("int-1"),
    ):
        with pytest.raises(NotConfiguredError, match="CHANNEL_WHATSAPP_REDIS_URL"):
            await call


async def test_release_pending_for_drops_the_pair_only_for_its_own_ask(fake_redis: FakeRedis):
    from tai42_channel_whatsapp.correlation import release_pending_for

    deadline = datetime.now(UTC) + timedelta(minutes=5)
    await reserve_pending(_PNID, _WA, _CALLBACK, deadline, interaction_id="int-A")

    # A different ask's id leaves the hold in place.
    assert await release_pending_for(_PNID, _WA, "int-X") is False
    assert _KEY in fake_redis.store
    # The holding ask's id releases it.
    assert await release_pending_for(_PNID, _WA, "int-A") is True
    assert _KEY not in fake_redis.store
    # Nothing held: a no-op.
    assert await release_pending_for(_PNID, _WA, "int-A") is False
