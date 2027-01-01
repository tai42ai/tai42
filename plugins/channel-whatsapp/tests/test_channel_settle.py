"""``WhatsAppChannel.settle`` — a delivered question ended: release the pair's hold."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from tai42_contract.channels import ChannelDeliveryError, ChannelSettlement
from tai42_kit.conversations.pending_reply import PendingReplyExistsError

from tai42_channel_whatsapp.channel import WhatsAppChannel
from tai42_channel_whatsapp.correlation import reserve_pending
from tai42_channel_whatsapp.endpoint_form_sidecar import EndpointForm, cache_endpoint_form, get_endpoint_form

from .conftest import (
    _FORM_SCHEMA,
    ALLOWED_A,
    CONNECTION_ID,
    PHONE_NUMBER_ID,
    FakeHttpx,
    FakeRedis,
    _accepted,
    _seed_flow_cache,
    form_delivery,
    make_delivery,
)

pytestmark = pytest.mark.usefixtures("whatsapp_env")

# The deadline the settled questions were delivered with.
_DEADLINE = datetime.now(UTC) + timedelta(minutes=5)
_PAIR_KEY = f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{ALLOWED_A}"


def _held_by(fake_redis: FakeRedis) -> str | None:
    raw = fake_redis.store.get(_PAIR_KEY)
    return None if raw is None else json.loads(raw)["interaction_id"]


async def _reserve(interaction_id: str) -> None:
    delivery = make_delivery(interaction_id=interaction_id)
    await reserve_pending(
        PHONE_NUMBER_ID, ALLOWED_A, delivery.callback_url, delivery.timeout_at, interaction_id=interaction_id
    )


@pytest.mark.parametrize("end", ["answered", "withdrawn"])
async def test_settle_frees_the_pair_so_a_second_form_is_accepted(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, end: str
):
    # The form's Flow is already published, so each delivery is the send alone.
    _seed_flow_cache(fake_redis)
    channel = WhatsAppChannel()
    fake_httpx.responses.append(_accepted("wamid.A"))
    await channel.deliver(form_delivery(_FORM_SCHEMA, interaction_id="int-A"))
    assert _held_by(fake_redis) == "int-A"
    # While A holds the pair, a second form to the same person is refused.
    with pytest.raises(PendingReplyExistsError):
        await channel.deliver(form_delivery(_FORM_SCHEMA, interaction_id="int-B"))

    await channel.settle(
        ChannelSettlement(
            interaction_id="int-A",
            recipient=ALLOWED_A,
            timeout_at=_DEADLINE,
            end=end,  # type: ignore[arg-type]
        )
    )

    fake_httpx.responses.append(_accepted("wamid.B"))
    await channel.deliver(form_delivery(_FORM_SCHEMA, interaction_id="int-B"))
    assert _held_by(fake_redis) == "int-B"
    sends = [c for c in fake_httpx.calls if c["url"].endswith("/messages")]
    assert [c["json"]["interactive"]["action"]["parameters"]["flow_token"] for c in sends] == [
        f"tai42-f:{PHONE_NUMBER_ID}:{ALLOWED_A}:{question}" for question in ("int-A", "int-B")
    ]


async def test_settle_releases_the_hold_of_the_identity_the_ask_went_from(fake_redis: FakeRedis):
    other_number_id = "PNID-OTHER"
    delivery = make_delivery(interaction_id="int-A")
    await reserve_pending(
        other_number_id, ALLOWED_A, delivery.callback_url, delivery.timeout_at, interaction_id="int-A"
    )
    other_pair = f"channel:whatsapp:pending:{other_number_id}:{ALLOWED_A}"
    assert other_pair in fake_redis.store

    await WhatsAppChannel().settle(
        ChannelSettlement(
            interaction_id="int-A",
            recipient=ALLOWED_A,
            sender_identity=other_number_id,
            timeout_at=_DEADLINE,
            end="withdrawn",
        )
    )

    assert other_pair not in fake_redis.store


async def test_settle_finds_the_hold_of_a_typed_number(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    channel = WhatsAppChannel()
    await channel.deliver(make_delivery(interaction_id="int-A", recipient=f"+{ALLOWED_A}"))
    assert _held_by(fake_redis) == "int-A"

    await channel.settle(
        ChannelSettlement(interaction_id="int-A", recipient=f"+{ALLOWED_A}", timeout_at=_DEADLINE, end="answered")
    )

    assert _held_by(fake_redis) is None


@pytest.mark.parametrize("sender_identity", [None, PHONE_NUMBER_ID])
async def test_settle_on_a_refused_connection_releases_the_pair(
    stub_app, fake_redis: FakeRedis, sender_identity: str | None
):
    await _reserve("int-A")
    stub_app.connectors.refuse(CONNECTION_ID, "The connection was refused by the service.")

    await WhatsAppChannel().settle(
        ChannelSettlement(
            interaction_id="int-A",
            recipient=ALLOWED_A,
            sender_identity=sender_identity,
            timeout_at=_DEADLINE,
            end="withdrawn",
        )
    )

    assert _held_by(fake_redis) is None
    # No served connection is resolved, so no credential is read.
    assert stub_app.connectors.reads == ([("list", "whatsapp")] if sender_identity is None else [])


async def test_settle_never_drops_another_asks_reservation(fake_redis: FakeRedis):
    await _reserve("int-A")

    await WhatsAppChannel().settle(
        ChannelSettlement(interaction_id="int-X", recipient=ALLOWED_A, timeout_at=_DEADLINE, end="withdrawn")
    )

    assert _held_by(fake_redis) == "int-A"


async def test_settle_is_a_no_op_when_nothing_is_pending(fake_redis: FakeRedis):
    await WhatsAppChannel().settle(
        ChannelSettlement(interaction_id="int-A", recipient=ALLOWED_A, timeout_at=_DEADLINE, end="withdrawn")
    )
    # A second settle of the same ask is the same no-op.
    await WhatsAppChannel().settle(
        ChannelSettlement(interaction_id="int-A", recipient=ALLOWED_A, timeout_at=_DEADLINE, end="withdrawn")
    )

    assert fake_redis.store == {}


async def test_settle_without_a_recipient_touches_nothing(fake_redis: FakeRedis):
    await _reserve("int-A")
    before = dict(fake_redis.store)
    events_before = list(fake_redis.events)

    await WhatsAppChannel().settle(ChannelSettlement(interaction_id="int-A", timeout_at=_DEADLINE, end="withdrawn"))

    # ``deliver`` refuses a missing recipient before any reservation, so there is nothing to release.
    assert fake_redis.store == before
    assert fake_redis.events == events_before


async def test_settle_drops_the_endpoint_form_sidecar(fake_redis: FakeRedis):
    delivery = make_delivery(interaction_id="int-A")
    await _reserve("int-A")
    form = EndpointForm(
        schema={"type": "object"}, pages=None, reactions=None, option_fields=[], invalid={}, required={}
    )
    await cache_endpoint_form("int-A", form, delivery.timeout_at)
    assert await get_endpoint_form("int-A") is not None

    await WhatsAppChannel().settle(
        ChannelSettlement(interaction_id="int-A", recipient=ALLOWED_A, timeout_at=_DEADLINE, end="withdrawn")
    )

    assert await get_endpoint_form("int-A") is None
    assert _held_by(fake_redis) is None


async def test_settle_store_fault_raises_a_retryable_delivery_error(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    async def _down(*_args: object, **_kwargs: object) -> int:
        raise RedisConnectionError("connection refused")

    monkeypatch.setattr(fake_redis, "eval", _down)

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await WhatsAppChannel().settle(
            ChannelSettlement(interaction_id="int-A", recipient=ALLOWED_A, timeout_at=_DEADLINE, end="withdrawn")
        )
    assert excinfo.value.retryable is True
