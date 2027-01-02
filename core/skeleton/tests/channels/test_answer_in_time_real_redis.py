"""An answer given in time on a live Redis, whose keys expire by themselves: the ask returns it although the send ran
to the deadline."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from tai42_contract.channels import ChannelDelivery, SendOutcome
from tai42_contract.interactions import AskAnswer
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.routers import interactions as router

from .._deployment_settings import set_public_base_url
from .._env_gated_tiers import require_real_redis
from .._fakes.addressing_channels import DeliverOnlyChannel
from ..routers.interactions._harness import make_request

pytestmark = pytest.mark.integration

# A budget of a broken number of seconds: a list whose life is cut to whole seconds ends before the deadline.
_BUDGET_SECONDS = 2.9


class _AnswerThenHang(DeliverOnlyChannel):
    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        ticket = delivery.callback_url.rsplit("/", 1)[-1]
        resp = await router.callback(
            make_request("POST", path_params={"ticket": ticket}, body=b'{"answer": "in time"}')
        )
        assert resp.status_code == 200
        await asyncio.sleep(10 * _BUDGET_SECONDS)
        return self.outcome(delivery, [])


async def test_an_answer_in_time_outlives_a_send_that_ran_to_the_deadline(monkeypatch, register_channel) -> None:
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", require_real_redis("the reply list's own expiry"))
    monkeypatch.setenv("INTERACTIONS_KEY_PREFIX", f"interactions-{uuid4().hex}:")
    set_public_base_url(monkeypatch, "https://cb.example")
    reset_all_settings()
    register_channel("hang", _AnswerThenHang())
    settings = interactions_settings()
    try:
        assert await ask("q", channel="hang", timeout=_BUDGET_SECONDS) == AskAnswer(
            answer="in time", reply_to=None, params=None
        )
    finally:
        async with client_ctx(RedisClient, settings.redis) as r:
            keys = [key async for key in r.scan_iter(match=f"{settings.key_prefix}*")]
            if keys:
                await r.delete(*keys)
