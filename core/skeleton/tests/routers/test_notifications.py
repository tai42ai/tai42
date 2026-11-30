"""Notifications router: the authed inbox door returns what the caller may read of the sink's
records, newest-first, inside the ``{"data": ...}`` envelope."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from starlette.requests import Request

from tai42_skeleton.access_control.write_audience import Addressee
from tai42_skeleton.channels import notifications_sink
from tai42_skeleton.operations import notifications as notifications_ops
from tai42_skeleton.operations.response_models.notifications import NotificationRecord
from tai42_skeleton.routers import notifications as router

from .._fakes.caller_identity import bound_caller_identity


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    # the interactions surface is OFF with no Redis. These tests exercise the ON
    # feature, so configure its store — the fake connection still stands in; only the
    # presence gate reads this env var.
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://localhost:6379/0")


ALICE = Addressee(principal="alice", kind="human")


@contextmanager
def _identity(*, user_id: str, owner: str | None = None, admin: bool = False) -> Iterator[None]:
    """Bind a caller: ``owner`` set makes it a minted key acting as ``owner`` (restricted unless
    ``admin``), ``owner=None`` an account acting as itself."""
    with bound_caller_identity(user_id, owner=owner, is_admin=admin):
        yield


def _get_request() -> Request:
    scope = {"type": "http", "method": "GET", "path": "/api/notifications", "query_string": b"", "headers": []}
    return Request(scope)


async def test_list_notifications_empty(sink_redis) -> None:
    with _identity(user_id="op1", admin=True):
        resp = await router.list_notifications(_get_request())
    assert resp.status_code == 200
    assert json.loads(bytes(resp.body)) == {"data": {"notifications": []}}


async def test_list_notifications_returns_the_caller_s_records_newest_first(sink_redis) -> None:
    first = await notifications_sink.record_notification("first", address=ALICE)
    second = await notifications_sink.record_notification("second", recipient="ops", address=ALICE)

    with _identity(user_id="alice"):
        resp = await router.list_notifications(_get_request())

    assert json.loads(bytes(resp.body)) == {"data": {"notifications": [second, first]}}


async def test_list_notifications_record_keys_equal_the_response_model_fields(sink_redis) -> None:
    await notifications_sink.record_notification("plain", address=ALICE)

    with _identity(user_id="alice"):
        resp = await router.list_notifications(_get_request())

    (served,) = json.loads(bytes(resp.body))["data"]["notifications"]
    assert set(served) == set(NotificationRecord.model_fields)


def _post_request(body: bytes) -> Request:
    scope = {"type": "http", "method": "POST", "path": "/api/notifications", "query_string": b"", "headers": []}
    delivered = {"done": False}

    async def receive():
        if delivered["done"]:
            return {"type": "http.disconnect"}
        delivered["done"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


async def test_notify_user_route_sends_and_wraps_in_envelope(monkeypatch) -> None:
    sent: list = []

    async def _helper(
        message,
        *,
        channel=None,
        recipient=None,
        audience=None,
        media=None,
        template=None,
        options=None,
        location=None,
        sections=None,
        header=None,
        footer=None,
        schema=None,
        data=None,
        pages=None,
        form_tag=None,
        wording=None,
    ):
        sent.append((message, channel, recipient, audience))

    monkeypatch.setattr(notifications_ops, "_notify_user", _helper)
    resp = await router.notify_user(_post_request(b'{"message": "hi", "channel": "telegram"}'))
    assert resp.status_code == 200
    assert json.loads(bytes(resp.body)) == {"data": "notification sent via 'telegram'"}
    assert sent == [("hi", "telegram", None, None)]


async def test_notify_user_route_threads_audience_to_helper(monkeypatch) -> None:
    sent: list = []

    async def _helper(
        message,
        *,
        channel=None,
        recipient=None,
        audience=None,
        media=None,
        template=None,
        options=None,
        location=None,
        sections=None,
        header=None,
        footer=None,
        schema=None,
        data=None,
        pages=None,
        form_tag=None,
        wording=None,
    ):
        sent.append((message, channel, recipient, audience))

    monkeypatch.setattr(notifications_ops, "_notify_user", _helper)
    resp = await router.notify_user(
        _post_request(b'{"message": "hi", "channel": "sms", "recipient": "+15550000000", "audience": "alice"}')
    )
    assert resp.status_code == 200
    # Both axes are threaded independently: recipient (address) AND audience (identity).
    assert sent == [("hi", "sms", "+15550000000", "alice")]


async def test_notify_user_route_maps_valueerror_to_400(monkeypatch) -> None:
    async def _helper(
        message,
        *,
        channel=None,
        recipient=None,
        audience=None,
        media=None,
        template=None,
        options=None,
        location=None,
        sections=None,
        header=None,
        footer=None,
        schema=None,
        data=None,
        pages=None,
        form_tag=None,
        wording=None,
    ):
        raise ValueError("channel must be a non-empty string")

    monkeypatch.setattr(notifications_ops, "_notify_user", _helper)
    resp = await router.notify_user(_post_request(b'{"message": "hi", "channel": ""}'))
    assert resp.status_code == 400
    assert "channel" in json.loads(bytes(resp.body))["error"]


async def test_notify_user_route_refuses_an_unknown_top_level_key_with_422(monkeypatch) -> None:
    sent: list[str] = []

    async def _helper(message, **_kwargs):  # pragma: no cover - never reached
        sent.append(message)

    monkeypatch.setattr(notifications_ops, "_notify_user", _helper)
    resp = await router.notify_user(_post_request(b'{"message": "hi", "recipent": "+15550000000"}'))
    assert resp.status_code == 422
    assert json.loads(bytes(resp.body))["error"] == [{"loc": ["recipent"], "type": "extra_forbidden"}]
    assert sent == []


async def test_notify_user_route_refuses_an_unknown_key_inside_a_rich_field_with_422(monkeypatch) -> None:
    monkeypatch.setattr(notifications_ops, "_notify_user", None)
    resp = await router.notify_user(
        _post_request(b'{"message": "hi", "location": {"latitude": 1, "longitude": 2, "lable": "x"}}')
    )
    assert resp.status_code == 422
    assert json.loads(bytes(resp.body))["error"] == [{"loc": ["location", "lable"], "type": "extra_forbidden"}]


# -- the read per principal on the read door -----------------------------------


def _ids(resp) -> list[str]:
    return [n["message"] for n in json.loads(bytes(resp.body))["data"]["notifications"]]


async def test_a_restricted_key_reads_only_the_records_of_its_own_acts(sink_redis) -> None:
    await notifications_sink.record_notification("broadcast")
    await notifications_sink.record_notification("by-keyA", address=ALICE, owner="alice", key="keyA")
    await notifications_sink.record_notification("for-alice", address=ALICE)
    await notifications_sink.record_notification("by-keyB", address=ALICE, owner="alice", key="keyB")
    with _identity(user_id="keyA", owner="alice"):
        resp = await router.list_notifications(_get_request())
    # keyA reads what it wrote — not the broadcast, not its owner's other records, not a sibling key's.
    assert _ids(resp) == ["by-keyA"]


async def test_a_member_never_reads_the_deployment_wide_feed(sink_redis) -> None:
    await notifications_sink.record_notification("broadcast")
    await notifications_sink.record_notification("for-alice", address=ALICE)
    with _identity(user_id="alice"):
        resp = await router.list_notifications(_get_request())
    assert _ids(resp) == ["for-alice"]


async def test_an_administrator_reads_their_feed_and_the_deployment_wide_one_never_another_s(sink_redis) -> None:
    await notifications_sink.record_notification("broadcast")
    await notifications_sink.record_notification("for-alice", address=ALICE)
    await notifications_sink.record_notification("for-op1", address=Addressee("op1", "human"))
    with _identity(user_id="op1", admin=True):
        resp = await router.list_notifications(_get_request())
    assert _ids(resp) == ["for-op1", "broadcast"]


async def test_an_addressed_record_stays_complete_when_the_deployment_wide_feed_is_flooded(
    sink_redis, monkeypatch
) -> None:
    from tai42_skeleton.channels.settings import ChannelsSettings

    cap = 5
    monkeypatch.setattr(notifications_sink, "channels_settings", lambda: ChannelsSettings(notifications_feed_max=cap))

    await notifications_sink.record_notification("by-keyA", address=ALICE, owner="alice", key="keyA")
    for i in range(cap + 3):
        await notifications_sink.record_notification(f"flood-{i}")

    with _identity(user_id="keyA", owner="alice"):
        assert _ids(await router.list_notifications(_get_request())) == ["by-keyA"]
    with _identity(user_id="alice"):
        assert _ids(await router.list_notifications(_get_request())) == ["by-keyA"]
