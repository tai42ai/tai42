"""The Slack correlation stores: the thread (corr:<ts>) and form (form:<id>) contract
ports, plus the deliver-path front doors and the Events delivery guard."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import ChannelDeliveryError, Correlation
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording
from tai42_kit.conversations.inbound_claim import DeliveryInFlightError
from tai42_kit.conversations.pending_reply import PendingReplyExistsError
from tai42_kit.settings import NotConfiguredError

from tai42_channel_slack.correlation import (
    claim_delivery,
    delete_form_record,
    get_form_record,
    settle_delivery,
    slack_form_correlation_store,
    slack_thread_correlation_store,
    store_correlation,
    store_form_record,
)

pytestmark = pytest.mark.usefixtures("slack_env")

_CALLBACK = "http://gateway/api/interactions/callback/ticket-9"
_SCHEMA = {"type": "object", "properties": {"full_name": {"type": "string"}}, "required": ["full_name"]}


def _deadline(seconds: float = 300) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _corr(callback_url: str = _CALLBACK, interaction_id: str = "int-1") -> Correlation:
    return Correlation(callback_url=callback_url, interaction_id=interaction_id, ttl_deadline=_deadline())


# -- the thread store (corr:<ts>) as the contract port ---------------------------


async def test_thread_set_get_round_trip(fake_redis):
    stored = await slack_thread_correlation_store.set_correlation(
        "11.22", _corr(interaction_id="int-9"), ttl_seconds=60
    )
    assert stored is True
    got = await slack_thread_correlation_store.get_correlation("11.22")
    assert got is not None
    assert got.callback_url == _CALLBACK
    assert got.interaction_id == "int-9"
    # Non-destructive peek: the reservation survives.
    assert await slack_thread_correlation_store.get_correlation("11.22") is not None


async def test_thread_round_trip_carries_on_mismatch_and_wording(fake_redis):
    # The ask's digression policy and per-send catalogue ride the thread record so the shared
    # answer ladder, reading it on a threaded reply, honours the policy and the caller's words.
    wording = Wording.model_validate({"answer": {"rejected": "Please answer yes or no: {reason}"}})
    entry = Correlation(
        callback_url=_CALLBACK,
        interaction_id="int-9",
        ttl_deadline=_deadline(),
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
        wording=wording,
    )
    await slack_thread_correlation_store.set_correlation("11.22", entry, ttl_seconds=60)

    got = await slack_thread_correlation_store.get_correlation("11.22")
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert got.wording is not None
    assert got.wording.answer is not None
    assert got.wording.answer.rejected == "Please answer yes or no: {reason}"


async def test_thread_round_trip_defaults_policy_and_wording_when_unset(fake_redis):
    await slack_thread_correlation_store.set_correlation("11.22", _corr(), ttl_seconds=60)
    got = await slack_thread_correlation_store.get_correlation("11.22")
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.RETRY
    assert got.wording is None


async def test_thread_get_unknown_returns_none(fake_redis):
    assert await slack_thread_correlation_store.get_correlation("99.99") is None


async def test_thread_set_is_nx(fake_redis):
    first = await slack_thread_correlation_store.set_correlation("11.22", _corr(interaction_id="a"), ttl_seconds=60)
    assert first is True
    second = await slack_thread_correlation_store.set_correlation("11.22", _corr(interaction_id="b"), ttl_seconds=60)
    assert second is False
    held = await slack_thread_correlation_store.get_correlation("11.22")
    assert held is not None
    assert held.interaction_id == "a"


@pytest.mark.parametrize("store", [slack_thread_correlation_store, slack_form_correlation_store])
@pytest.mark.parametrize("ttl", [0, -5])
async def test_port_non_positive_ttl_raises(fake_redis, store, ttl: int):
    with pytest.raises(ValueError, match="TTL must be positive"):
        await store.set_correlation("11.22", _corr(), ttl_seconds=ttl)
    assert fake_redis.store == {}


async def test_thread_release_is_idempotent(fake_redis):
    await slack_thread_correlation_store.set_correlation("11.22", _corr(), ttl_seconds=60)
    await slack_thread_correlation_store.release_correlation("11.22")
    assert await slack_thread_correlation_store.get_correlation("11.22") is None
    await slack_thread_correlation_store.release_correlation("11.22")  # no-op, never an error


# -- the deliver-path front door for the thread store ----------------------------


async def test_store_correlation_writes_record_and_positive_ttl(fake_redis):
    timeout_at = datetime.now(UTC) + timedelta(seconds=120)

    await store_correlation("11.22", _CALLBACK, "int-9", timeout_at)

    record = Correlation.model_validate_json(fake_redis.store["channel:slack:corr:11.22"])
    assert record.callback_url == _CALLBACK
    assert record.interaction_id == "int-9"
    assert record.ttl_deadline == timeout_at
    ttl = fake_redis.ttls["channel:slack:corr:11.22"]
    assert ttl is not None
    assert 0 < ttl <= 120


async def test_store_correlation_carries_on_mismatch_and_wording(fake_redis):
    timeout_at = datetime.now(UTC) + timedelta(seconds=120)
    wording = Wording.model_validate({"lines": {"reply": "Reply below."}})

    await store_correlation(
        "11.22",
        _CALLBACK,
        "int-9",
        timeout_at,
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
        wording=wording,
    )

    record = Correlation.model_validate_json(fake_redis.store["channel:slack:corr:11.22"])
    assert record.on_mismatch == AnswerMismatchPolicy.BRIDGE
    assert record.wording == wording


async def test_store_correlation_expired_budget_raises_and_writes_nothing(fake_redis):
    with pytest.raises(ChannelDeliveryError, match="has already passed"):
        await store_correlation("11.22", _CALLBACK, "int-9", datetime.now(UTC) - timedelta(seconds=1))

    assert fake_redis.store == {}


async def test_store_correlation_refuses_a_ts_already_held(fake_redis):
    await store_correlation("11.22", _CALLBACK, "int-9", _deadline())

    with pytest.raises(PendingReplyExistsError):
        await store_correlation("11.22", _CALLBACK, "int-10", _deadline())

    held = await slack_thread_correlation_store.get_correlation("11.22")
    assert held is not None
    assert held.interaction_id == "int-9"


# -- the form store (form:<interaction_id>) as the contract port -----------------


async def test_form_port_get_projects_the_rich_record(fake_redis):
    # The port get projects the SAME record store_form_record wrote down to the three
    # port fields (the interaction id IS the key), so the ladder can forward it.
    await store_form_record("int-9", _CALLBACK, _SCHEMA, "Give details", _deadline())
    got = await slack_form_correlation_store.get_correlation("int-9")
    assert got is not None
    assert got.callback_url == _CALLBACK
    assert got.interaction_id == "int-9"


async def test_form_port_get_unknown_returns_none(fake_redis):
    assert await slack_form_correlation_store.get_correlation("nope") is None


async def test_form_port_release_deletes_the_record(fake_redis):
    await store_form_record("int-9", _CALLBACK, _SCHEMA, "q", _deadline())
    await slack_form_correlation_store.release_correlation("int-9")
    assert await get_form_record("int-9") is None


async def test_store_form_record_writes_rich_json_and_positive_ttl(fake_redis):
    timeout_at = datetime.now(UTC) + timedelta(seconds=120)

    await store_form_record("int-9", _CALLBACK, _SCHEMA, "Give details", timeout_at)

    key = "channel:slack:form:int-9"
    record = json.loads(fake_redis.store[key])
    assert record == {
        "callback_url": _CALLBACK,
        "interaction_id": "int-9",
        "ttl_deadline": timeout_at.isoformat().replace("+00:00", "Z"),
        "on_mismatch": "retry",
        "schema": _SCHEMA,
        "question": "Give details",
    }
    ttl = fake_redis.ttls[key]
    assert ttl is not None
    assert 0 < ttl <= 120


async def test_store_form_record_carries_wording_and_on_mismatch(fake_redis):
    # The per-send ``wording`` and the digression policy ride the record so the modal built AT
    # CLICK TIME and every re-render read the caller's words, and the ladder reads the policy.
    timeout_at = datetime.now(UTC) + timedelta(seconds=120)
    wording = Wording.model_validate(
        {"form": {"title": "Tell us about you", "cancel": "Not now"}, "answer": {"rejected": "Try again: {reason}"}}
    )

    await store_form_record(
        "int-9",
        _CALLBACK,
        _SCHEMA,
        "Give details",
        timeout_at,
        wording=wording,
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
    )

    record = json.loads(fake_redis.store["channel:slack:form:int-9"])
    assert record["wording"]["form"]["title"] == "Tell us about you"
    assert record["wording"]["form"]["cancel"] == "Not now"
    assert record["wording"]["answer"]["rejected"] == "Try again: {reason}"
    assert record["on_mismatch"] == "bridge"


async def test_store_form_record_omits_absent_wording(fake_redis):
    await store_form_record("int-9", _CALLBACK, _SCHEMA, "q", datetime.now(UTC) + timedelta(seconds=60))

    record = await get_form_record("int-9")
    assert record is not None
    assert "wording" not in record
    # The policy always rides the record (the default when unset).
    assert record["on_mismatch"] == "retry"


async def test_form_port_get_copies_on_mismatch_and_wording_into_the_correlation(fake_redis):
    # The ladder reads the ask's policy and refusal sentence off the projected Correlation.
    wording = Wording.model_validate({"answer": {"rejected": "No: {reason}"}})
    await store_form_record(
        "int-9",
        _CALLBACK,
        _SCHEMA,
        "q",
        _deadline(),
        wording=wording,
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
    )

    got = await slack_form_correlation_store.get_correlation("int-9")
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert got.wording is not None
    assert got.wording.answer is not None
    assert got.wording.answer.rejected == "No: {reason}"


async def test_store_form_record_expired_budget_raises_and_writes_nothing(fake_redis):
    with pytest.raises(ChannelDeliveryError, match="has already passed"):
        await store_form_record("int-9", _CALLBACK, _SCHEMA, "q", datetime.now(UTC) - timedelta(seconds=1))

    assert fake_redis.store == {}


async def test_store_form_record_refuses_an_interaction_already_held(fake_redis):
    await store_form_record("int-9", _CALLBACK, _SCHEMA, "first", _deadline())

    with pytest.raises(PendingReplyExistsError):
        await store_form_record("int-9", _CALLBACK, _SCHEMA, "second", _deadline())

    record = await get_form_record("int-9")
    assert record is not None
    assert record["question"] == "first"


async def test_get_form_record_round_trips_and_misses(fake_redis):
    await store_form_record("int-9", _CALLBACK, _SCHEMA, "q", datetime.now(UTC) + timedelta(seconds=60))

    record = await get_form_record("int-9")
    assert record is not None
    assert record["schema"] == _SCHEMA
    assert await get_form_record("nope") is None


async def test_delete_form_record_removes_it(fake_redis):
    await store_form_record("int-9", _CALLBACK, _SCHEMA, "q", datetime.now(UTC) + timedelta(seconds=60))

    await delete_form_record("int-9")

    assert await get_form_record("int-9") is None


# -- the Events-API delivery guard -----------------------------------------------


async def test_a_claimed_event_is_in_flight_then_done_for_the_dedupe_window(fake_redis):
    claim = await claim_delivery("Ev1")
    assert claim is not None
    with pytest.raises(DeliveryInFlightError):
        await claim_delivery("Ev1")
    async with settle_delivery(claim):
        pass
    assert fake_redis.store["channel:slack:event:Ev1"] == "done"
    assert fake_redis.ttls["channel:slack:event:Ev1"] == 172_800
    assert await claim_delivery("Ev1") is None


async def test_a_failed_event_releases_its_claim_for_the_retry(fake_redis):
    claim = await claim_delivery("Ev1")
    assert claim is not None
    with pytest.raises(RuntimeError):
        async with settle_delivery(claim):
            raise RuntimeError("handling failed")
    assert await claim_delivery("Ev1") is not None


async def test_missing_redis_url_fails_loudly_through_the_kit_client(stub_app, monkeypatch: pytest.MonkeyPatch):
    # Every record reaches Redis through the kit client, which refuses an unset URL and names the
    # channel's own setting.
    from tai42_kit.clients import client_ctx
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_SLACK_REDIS_URL")
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    reset_all_settings()
    monkeypatch.setattr(stub_app.clients, "client_ctx", client_ctx)

    for call in (
        slack_thread_correlation_store.set_correlation("11.22", _corr(), ttl_seconds=60),
        slack_thread_correlation_store.get_correlation("11.22"),
        slack_thread_correlation_store.release_correlation("11.22"),
        slack_form_correlation_store.get_correlation("int-9"),
        slack_form_correlation_store.release_correlation("int-9"),
        store_correlation("11.22", _CALLBACK, "int-9", _deadline()),
        store_form_record("int-9", _CALLBACK, _SCHEMA, "q", _deadline()),
        get_form_record("int-9"),
        delete_form_record("int-9"),
        claim_delivery("Ev1"),
    ):
        with pytest.raises(NotConfiguredError, match="CHANNEL_SLACK_REDIS_URL"):
            await call


async def test_specific_redis_url_configures_the_store(fake_redis):
    # The store URL is set by slack_env — a store call goes through, no config error.
    assert await slack_thread_correlation_store.get_correlation("nope") is None


async def test_default_namespace_redis_url_configures_the_store(fake_redis, stub_app, monkeypatch: pytest.MonkeyPatch):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_SLACK_REDIS_URL")
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://shared:6379/0")
    reset_all_settings()
    urls: list[str] = []
    stub_ctx = stub_app.clients.client_ctx

    def recording_ctx(client_cls: type, settings: Any = None, **kwargs: Any) -> Any:
        urls.append(settings.client_kwargs()["url"])
        return stub_ctx(client_cls, settings, **kwargs)

    monkeypatch.setattr(stub_app.clients, "client_ctx", recording_ctx)

    # The resolved setting falls back to the default namespace.
    assert await slack_thread_correlation_store.get_correlation("nope") is None
    assert urls == ["redis://shared:6379/0"]
