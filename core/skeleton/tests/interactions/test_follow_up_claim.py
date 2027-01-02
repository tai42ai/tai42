"""The claim of what follows a run's end: held by the first to make it, as long as the end may be delivered again."""

from __future__ import annotations

import pytest

from tai42_skeleton.interactions import follow_up_claim
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore


async def test_an_end_is_claimed_once_for_as_long_as_it_may_be_delivered_again(
    monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx
) -> None:
    settings = InteractionsSettings()
    monkeypatch.setattr(follow_up_claim, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(follow_up_claim, "interactions_settings", lambda: settings)
    monkeypatch.setattr(follow_up_claim, "redelivery_horizon_seconds", lambda: 300)

    assert await follow_up_claim.claim_follow_up("end-1") is True
    assert await follow_up_claim.claim_follow_up("end-1") is False
    assert await follow_up_claim.claim_follow_up("end-2") is True

    key = InteractionStore(settings.key_prefix).follow_up_claim_key("end-1")
    assert 0 < await fake_redis.ttl(key) <= 300
