"""The internal notifications sink: one pipeline landing a record on its readers' feeds, and a
reader's read of its own feed and, for an administrator, the deployment-wide one — against the fake
pooled redis. Every stored record is self-contained JSON; a malformed one raises on read.
"""

from __future__ import annotations

import json

import pytest
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.access_control.write_audience import Addressee
from tai42_skeleton.channels import notifications_sink
from tai42_skeleton.channels.notifications_sink import NotificationSink, NotificationSubject, notification_id
from tai42_skeleton.channels.settings import ChannelsSettings
from tai42_skeleton.interactions.settings import InteractionsSettings

from .._interactions_store import configure_interactions_store

# The default interactions key prefix, the namespace the sink shares with the
# interactions keys; the direct-sink tests build a sink under it explicitly.
_DEFAULT_PREFIX = "interactions:"

# A feed bound comfortably above the handful of records the roundtrip tests write,
# so their assertions see every record; the retention test sets its own small cap.
_TEST_FEED_MAX = 1000

# The per-identity feed idle TTL (seconds) the direct-sink tests build a sink with;
# the TTL test drives the fake clock past it.
_TEST_FEED_TTL = 30 * 86400


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    # ``record_notification`` refuses when the interactions store is OFF; these tests
    # exercise the ON sink, so configure its store — the fake connection still stands
    # in, only the presence gate reads this env var.
    configure_interactions_store(monkeypatch)


_DEPLOYMENT_FEED = f"{_DEFAULT_PREFIX}notifications:feed"

ALICE = Addressee(principal="alice", kind="human")
ROBOT = Addressee(principal="robot", kind="service")


def _feed(identity: str) -> str:
    return f"{_DEFAULT_PREFIX}notifications:identity:{identity}"


def _sink(cap: int = _TEST_FEED_MAX, ttl: int = _TEST_FEED_TTL) -> NotificationSink:
    return NotificationSink(_DEFAULT_PREFIX, cap, ttl)


def _ids(records: list[dict]) -> list[str]:
    return [record["id"] for record in records]


async def test_record_returns_the_stored_record(fake_redis) -> None:
    record = await _sink().record(fake_redis, "deploy started", "ops")

    assert record["message"] == "deploy started"
    assert record["recipient"] == "ops"
    assert record["id"]
    assert record["created_at"]
    assert (record["audience"], record["owner"], record["key"], record["about"]) == (None, None, None, None)


async def test_a_write_s_owner_key_and_about_are_stored(fake_redis) -> None:
    subject = NotificationSubject.record("hooks", "nightly", owner="carol")
    record = await _sink().record(fake_redis, "hi", None, address=ALICE, owner="bob", key="k-bob", subject=subject)

    assert record["audience"] == "alice"
    assert record["owner"] == "bob"
    assert record["key"] == "k-bob"
    assert record["about"] == {"kind": "hooks", "name": "nightly"}


async def test_a_record_lands_on_each_reader_s_feed_once_in_one_pipeline(fake_redis) -> None:
    sink = _sink()
    subject = NotificationSubject.run("run-1", principal="carol", key="k-carol")
    record = await sink.record(fake_redis, "hi", None, address=ALICE, owner="bob", key="k-bob", subject=subject)

    for identity in ("alice", "bob", "k-bob", "carol", "k-carol"):
        assert await sink.read(fake_redis, identity, deployment_wide=False) == [record]
    # Addressed to a person: nothing on the deployment-wide feed.
    assert _DEPLOYMENT_FEED not in fake_redis._lists
    assert record["about"] == {"run": "run-1"}


async def test_a_record_whose_readers_are_one_principal_lands_once(fake_redis) -> None:
    sink = _sink()
    subject = NotificationSubject.record("hooks", "nightly", owner="alice")
    await sink.record(fake_redis, "mine", None, address=ALICE, owner="alice", subject=subject)

    assert len(fake_redis._lists[_feed("alice")]) == 1
    assert set(fake_redis._lists) == {_feed("alice")}


async def test_an_unaddressed_record_lands_deployment_wide_and_on_its_writer_s_feeds(fake_redis) -> None:
    sink = _sink()
    record = await sink.record(fake_redis, "to all", None, owner="root", key="k-root")

    assert set(fake_redis._lists) == {_DEPLOYMENT_FEED, _feed("root"), _feed("k-root")}
    assert await sink.read(fake_redis, "someone", deployment_wide=True) == [record]
    assert await sink.read(fake_redis, "someone", deployment_wide=False) == []


async def test_a_record_addressed_to_a_service_principal_lands_deployment_wide_in_its_place(fake_redis) -> None:
    sink = _sink()
    record = await sink.record(fake_redis, "for the robot", None, address=ROBOT)

    assert record["audience"] == "robot"
    assert set(fake_redis._lists) == {_DEPLOYMENT_FEED}


async def test_a_record_addressed_to_the_deployment_s_own_principal_lands_on_its_own_feed(fake_redis) -> None:
    sink = _sink()
    record = await sink.record(fake_redis, "for the deployment", None, address=Addressee("deployment", "deployment"))

    assert record["audience"] == "deployment"
    assert set(fake_redis._lists) == {_feed("deployment")}


async def test_the_platform_s_notice_about_a_thing_lands_deployment_wide_and_on_its_owner_s_feed(fake_redis) -> None:
    sink = _sink()
    subject = NotificationSubject.record("hooks", "nightly", owner="carol")
    record = await sink.record(fake_redis, "a hook run failed", None, subject=subject)

    assert set(fake_redis._lists) == {_DEPLOYMENT_FEED, _feed("carol")}
    assert record["owner"] is None
    assert record["key"] is None


async def test_the_read_merges_the_two_feeds_newest_first_each_id_once(fake_redis) -> None:
    sink = _sink()
    broadcast = await sink.record(fake_redis, "to all", None, owner="root")
    addressed = await sink.record(fake_redis, "for root", None, address=Addressee("root", "human"))

    assert await sink.read(fake_redis, "root", deployment_wide=True) == [addressed, broadcast]
    assert await sink.read(fake_redis, "root", deployment_wide=False) == [addressed, broadcast]


async def test_a_second_write_of_one_writer_given_id_is_one_record_to_the_read(fake_redis) -> None:
    sink = _sink()
    given = notification_id("owner_transfers", "row-1", "alice")
    await sink.record(fake_redis, "told", None, address=ALICE, notification_id=given)
    await sink.record(fake_redis, "told", None, address=ALICE, notification_id=given)

    assert _ids(await sink.read(fake_redis, "alice", deployment_wide=False)) == [given]


def test_the_writer_given_id_is_uuid5_over_its_parts_joined_by_a_newline() -> None:
    import uuid

    assert notification_id("owner_transfers", "row-1", "alice") == str(
        uuid.uuid5(uuid.NAMESPACE_URL, "owner_transfers\nrow-1\nalice")
    )
    assert notification_id("owner_transfers", "row-1", "alice") != notification_id("principal_ends", "row-1", "alice")
    with pytest.raises(ValueError, match="holds a newline"):
        notification_id("a\nb")


async def test_read_empty_feed_returns_empty_list(fake_redis) -> None:
    assert await _sink().read(fake_redis, "alice", deployment_wide=True) == []


async def test_every_feed_evicts_oldest_beyond_the_cap(fake_redis) -> None:
    # Every feed is a bounded newest-first ring: more than the cap keeps the newest ``cap``.
    cap = 3
    sink = _sink(cap=cap)
    written = [await sink.record(fake_redis, f"m-{i}", None, address=ALICE) for i in range(cap + 2)]
    broadcast = [await sink.record(fake_redis, f"b-{i}", None) for i in range(cap + 2)]

    assert await sink.read(fake_redis, "alice", deployment_wide=False) == list(reversed(written[-cap:]))
    assert len(fake_redis._lists[_DEPLOYMENT_FEED]) == cap
    assert _ids(await sink.read(fake_redis, "x", deployment_wide=True)) == _ids(list(reversed(broadcast[-cap:])))


async def test_an_addressed_record_survives_a_flood_of_the_deployment_wide_feed(fake_redis) -> None:
    cap = 3
    sink = _sink(cap=cap)
    addressed = await sink.record(fake_redis, "for alice", None, address=ALICE)
    for i in range(cap + 2):
        await sink.record(fake_redis, f"flood-{i}", None)

    assert await sink.read(fake_redis, "alice", deployment_wide=False) == [addressed]


async def test_read_raises_on_a_malformed_record(fake_redis) -> None:
    await fake_redis.lpush(_feed("alice"), "not-json")

    with pytest.raises(json.JSONDecodeError):
        await _sink().read(fake_redis, "alice", deployment_wide=False)


async def test_an_identity_feed_expires_but_the_deployment_wide_feed_does_not(fake_redis) -> None:
    ttl = 100
    sink = _sink(ttl=ttl)
    await sink.record(fake_redis, "for alice", None, address=ALICE, owner="root")

    assert _feed("alice") in fake_redis._ttls
    await sink.record(fake_redis, "to all", None)
    assert _DEPLOYMENT_FEED not in fake_redis._ttls

    fake_redis.advance(ttl + 1)
    assert await sink.read(fake_redis, "alice", deployment_wide=False) == []
    assert len(await sink.read(fake_redis, "x", deployment_wide=True)) == 1


async def test_an_identity_feed_ttl_rolls_forward_on_each_push(fake_redis) -> None:
    ttl = 100
    sink = _sink(ttl=ttl)
    await sink.record(fake_redis, "first", None, address=ALICE)
    fake_redis.advance(ttl - 1)
    await sink.record(fake_redis, "second", None, address=ALICE)
    fake_redis.advance(2)
    assert len(await sink.read(fake_redis, "alice", deployment_wide=False)) == 2


async def test_recipient_is_never_a_feed_key(fake_redis) -> None:
    sink = _sink()
    rec = await sink.record(fake_redis, "hi", "+15550000000", address=ALICE)
    assert rec["recipient"] == "+15550000000"
    assert await sink.read(fake_redis, "+15550000000", deployment_wide=False) == []


async def test_record_defaults_full_vocabulary_to_none(fake_redis) -> None:
    record = await _sink().record(fake_redis, "plain", None)
    for field in ("location", "sections", "header", "footer", "data", "pages"):
        assert record[field] is None


async def test_module_helpers_open_the_connection(sink_redis) -> None:
    written = await notifications_sink.record_notification("hello", recipient="team", address=ALICE)

    assert await notifications_sink.read_notifications("alice", deployment_wide=False) == [written]


async def test_record_notification_stores_full_vocabulary(sink_redis) -> None:
    from tai42_contract.channels import OptionSection, ReplyOption
    from tai42_contract.interactions.models import LocationElement, MediaItem, MediaKind

    location = LocationElement(latitude=51.5, longitude=-0.12, name="HQ")
    section = OptionSection(title="Pick", rows=[ReplyOption(text="Item A")])
    header = MediaItem(kind=MediaKind.IMAGE, url="https://example.com/h.png")

    await notifications_sink.record_notification("we are here", location=location)
    await notifications_sink.record_notification("choose", sections=[section], header=header, footer="ps")

    records = await notifications_sink.read_notifications("x", deployment_wide=True)
    assert records[1]["location"] == location.model_dump(mode="json")
    assert records[1]["sections"] is None
    assert records[0]["sections"] == [section.model_dump(mode="json")]
    assert records[0]["header"] == header.model_dump(mode="json")
    assert records[0]["footer"] == "ps"
    assert records[0]["location"] is None


async def test_record_notification_stores_form_data_and_pages(sink_redis) -> None:
    from tai42_contract.interactions.models import FieldElement, FormData, FormOption, FormPage

    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    data = FormData(values={"name": "Ada"}, options={"name": [FormOption(value="Ada")]})
    pages = [FormPage(title="You", elements=[FieldElement(kind="field", name="name")])]

    await notifications_sink.record_notification("fill this in", schema=schema, data=data, pages=pages)

    records = await notifications_sink.read_notifications("x", deployment_wide=True)
    assert records[0]["schema"] == schema
    assert records[0]["data"] == data.model_dump(mode="json")
    assert records[0]["pages"] == [page.model_dump(mode="json") for page in pages]


async def test_module_writer_sets_the_identity_feed_ttl(monkeypatch, fake_redis) -> None:
    settings = InteractionsSettings()

    monkeypatch.setattr(notifications_sink, "client_ctx", client_ctx_yielding(fake_redis))
    monkeypatch.setattr(notifications_sink, "interactions_settings", lambda: settings)
    monkeypatch.setattr(
        notifications_sink, "channels_settings", lambda: ChannelsSettings(notifications_feed_ttl_seconds=123)
    )

    await notifications_sink.record_notification("for-alice", address=ALICE)

    assert fake_redis._ttls[f"{settings.key_prefix}notifications:identity:alice"] == fake_redis.time + 123


async def test_feed_keys_are_scoped_by_the_interactions_key_prefix(monkeypatch, fake_redis) -> None:
    # Two deployments sharing one interactions Redis under distinct INTERACTIONS_KEY_PREFIX
    # values never collide on a feed key.
    settings = InteractionsSettings(key_prefix="tenant-b:")

    monkeypatch.setattr(notifications_sink, "client_ctx", client_ctx_yielding(fake_redis))
    monkeypatch.setattr(notifications_sink, "interactions_settings", lambda: settings)

    await notifications_sink.record_notification("scoped", owner="root")

    assert set(fake_redis._lists) == {"tenant-b:notifications:feed", "tenant-b:notifications:identity:root"}
    stored = json.loads(fake_redis._lists["tenant-b:notifications:feed"][0])
    assert stored["message"] == "scoped"


async def test_an_identity_s_feed_is_removed_whole_and_no_other(sink_redis) -> None:
    await notifications_sink.record_notification("for-alice", address=ALICE, owner="root")

    await notifications_sink.remove_identity_feed("alice")
    await notifications_sink.remove_identity_feed("nobody")

    assert await notifications_sink.read_notifications("alice", deployment_wide=False) == []
    assert len(await notifications_sink.read_notifications("root", deployment_wide=False)) == 1


async def test_removing_a_feed_with_no_interactions_store_opens_no_connection(monkeypatch) -> None:
    monkeypatch.setattr(notifications_sink, "interactions_store_configured", lambda: False)
    monkeypatch.setattr(notifications_sink, "client_ctx", None)

    await notifications_sink.remove_identity_feed("alice")
