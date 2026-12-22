"""The Telegram :class:`CorrelationStore` over the plugin-owned Redis keys.

Conformance for the contract port: a NX reserve, a non-destructive peek, and an
idempotent release round-trip on the fake redis, plus the one-pending-per-anchor
guarantee the ``set_correlation`` NX enforces, and the per-item inbound claim.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import Correlation
from tai42_kit.conversations.inbound_claim import DeliveryInFlightError
from tai42_kit.conversations.pending_reply import PendingReplyExistsError
from tai42_kit.settings import NotConfiguredError

from tai42_channel_telegram.correlation import (
    StoredOption,
    claim_delivery,
    get_options,
    scoped_correlation_key,
    set_options,
    settle_delivery,
)
from tai42_channel_telegram.correlation import telegram_correlation_store as store

_CALLBACK = "https://example.test/api/interactions/callback/tkt"


def _opts(*texts: str) -> list[StoredOption]:
    """Index-keyed StoredOption records (no author-set ids) for the given texts."""
    return [StoredOption(callback_data=str(index), text=text) for index, text in enumerate(texts)]


def _entry(callback_url: str = _CALLBACK, interaction_id: str = "int-1") -> Correlation:
    return Correlation(
        callback_url=callback_url,
        interaction_id=interaction_id,
        ttl_deadline=datetime.now(UTC) + timedelta(minutes=10),
    )


async def test_set_writes_prefixed_key_with_ttl(fake_redis):
    stored = await store.set_correlation("42", _entry(), ttl_seconds=600)
    assert stored is True
    assert "channel:telegram:corr:42" in fake_redis.data
    assert fake_redis.ttls == {"channel:telegram:corr:42": 600}


async def test_get_round_trips_the_record(fake_redis):
    entry = _entry(interaction_id="int-99")
    await store.set_correlation("42", entry, ttl_seconds=600)
    got = await store.get_correlation("42")
    assert got is not None
    assert got.callback_url == _CALLBACK
    assert got.interaction_id == "int-99"
    # A peek is non-destructive: the reservation survives.
    assert "channel:telegram:corr:42" in fake_redis.data


async def test_get_unknown_returns_none(fake_redis):
    assert await store.get_correlation("99") is None


async def test_release_removes_key_and_is_idempotent(fake_redis):
    await store.set_correlation("42", _entry(), ttl_seconds=600)
    await store.release_correlation("42")
    assert fake_redis.data == {}
    assert fake_redis.ttls == {}
    # A second release on the now-free key is a no-op, never an error.
    await store.release_correlation("42")


async def test_set_is_nx_one_pending_per_anchor(fake_redis):
    # The first reserve holds the anchor; a second reserve on the SAME key is refused
    # (False) rather than overwriting the live reservation — the one-pending guarantee.
    assert await store.set_correlation("42", _entry(interaction_id="first"), ttl_seconds=600) is True
    assert await store.set_correlation("42", _entry(interaction_id="second"), ttl_seconds=600) is False
    held = await store.get_correlation("42")
    assert held is not None
    assert held.interaction_id == "first"


async def test_reserve_refuses_an_anchor_already_held(fake_redis):
    # The channel reserves through ``reserve``: a second question on a held anchor raises
    # instead of being dropped, and the first reservation stays.
    await store.reserve("42", _entry(interaction_id="first"))
    with pytest.raises(PendingReplyExistsError, match="already pending"):
        await store.reserve("42", _entry(interaction_id="second"))
    held = await store.get_correlation("42")
    assert held is not None
    assert held.interaction_id == "first"


async def test_missing_redis_url_fails_loudly_through_the_kit_client(stub_app, monkeypatch: pytest.MonkeyPatch):
    # The store reaches Redis through the kit client, which refuses an unset URL and names the
    # channel's own setting.
    from tai42_kit.clients import client_ctx
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TELEGRAM_REDIS_URL")
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    reset_all_settings()
    monkeypatch.setattr(stub_app.clients, "client_ctx", client_ctx)

    with pytest.raises(NotConfiguredError, match="CHANNEL_TELEGRAM_REDIS_URL"):
        await store.set_correlation("42", _entry(), ttl_seconds=600)
    with pytest.raises(NotConfiguredError, match="CHANNEL_TELEGRAM_REDIS_URL"):
        await store.get_correlation("42")
    with pytest.raises(NotConfiguredError, match="CHANNEL_TELEGRAM_REDIS_URL"):
        await store.release_correlation("42")


async def test_specific_redis_url_configures_the_store(fake_redis):
    # The store URL is set by the channel_env fixture — a store call goes through
    # without a config error.
    assert await store.get_correlation("99") is None


async def test_scoped_key_isolates_the_same_message_id_across_chats(fake_redis):
    # A Telegram message_id is unique only PER CHAT: two chats can each anchor a pending
    # ask on message_id 42. The chat-scoped key keeps them in separate namespaces, so one
    # chat's reply can never resolve the other's ask.
    key_a = scoped_correlation_key("chatA", "42")
    key_b = scoped_correlation_key("chatB", "42")
    assert key_a == "chatA:42"
    await store.set_correlation(key_a, _entry(interaction_id="ask-A"), ttl_seconds=600)

    # Chat B's reply carries the same message_id 42 but resolves NOTHING — its scoped key
    # is a different Redis key entirely.
    assert await store.get_correlation(key_b) is None
    # Chat A's own reply still resolves its ask.
    got = await store.get_correlation(key_a)
    assert got is not None
    assert got.interaction_id == "ask-A"
    # The full Redis key is chat-namespaced.
    assert "channel:telegram:corr:chatA:42" in fake_redis.data
    assert "channel:telegram:corr:chatB:42" not in fake_redis.data


async def test_options_record_is_chat_scoped_the_same_way(fake_redis):
    # The option side record scopes by chat identically: a tap in chat B carrying the same
    # anchor message_id 42 finds no record, while chat A's own record resolves.
    await set_options("chatA", "42", _opts("red", "blue"), ttl_seconds=600)
    assert await get_options("chatB", "42") is None
    assert await get_options("chatA", "42") == _opts("red", "blue")
    assert "channel:telegram:opts:chatA:42" in fake_redis.data


@pytest.mark.parametrize("ttl", [0, -3])
async def test_set_options_non_positive_ttl_raises(fake_redis, ttl: int):
    # A non-positive TTL would mint an options record with no expiry — refused loudly,
    # and nothing is written.
    with pytest.raises(ValueError, match="TTL must be positive"):
        await set_options("chatA", "42", _opts("red", "blue"), ttl_seconds=ttl)
    assert fake_redis.data == {}


async def test_default_namespace_redis_url_configures_the_store(fake_redis, stub_app, monkeypatch: pytest.MonkeyPatch):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TELEGRAM_REDIS_URL")
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://shared:6379/0")
    reset_all_settings()
    urls: list[str] = []
    stub_ctx = stub_app.clients.client_ctx

    def recording_ctx(client_cls: type, settings: Any = None, **kwargs: Any) -> Any:
        urls.append(settings.client_kwargs()["url"])
        return stub_ctx(client_cls, settings, **kwargs)

    monkeypatch.setattr(stub_app.clients, "client_ctx", recording_ctx)

    # The resolved setting falls back to the default namespace.
    assert await store.get_correlation("99") is None
    assert urls == ["redis://shared:6379/0"]


async def test_a_claimed_update_is_in_flight_then_done_for_the_dedupe_ttl(fake_redis):
    claim = await claim_delivery("4242")
    assert claim is not None
    with pytest.raises(DeliveryInFlightError):
        await claim_delivery("4242")

    async with settle_delivery(claim):
        pass

    assert await claim_delivery("4242") is None
    assert fake_redis.data["channel:telegram:seen:4242"] == "done"
    assert fake_redis.ttls["channel:telegram:seen:4242"] == 172_800


async def test_a_failed_update_releases_its_claim_for_the_redelivery(fake_redis):
    claim = await claim_delivery("4242")
    assert claim is not None
    with pytest.raises(RuntimeError):
        async with settle_delivery(claim):
            raise RuntimeError("handling failed")

    assert await claim_delivery("4242") is not None
