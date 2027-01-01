"""End-to-end execution of the inbound-media metadata store's Lua scripts (real ``fakeredis[lua]``).

Runs the REAL ``_MEDIA_PUT_LUA`` / ``_MEDIA_BIND_LUA`` text, so the atomic hash+expiry-index step
each carries and the bind ownership/expiry/bound-state checks are exercised, not a stand-in.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from fakeredis import aioredis
from redis.exceptions import ResponseError
from tai42_contract.interactions.models import MediaKind

from tai42_skeleton.app.media_claiming_kinds import file_names_result
from tai42_skeleton.conversations.media_meta import (
    _MEDIA_PUT_LUA,
    ConversionOutcome,
    InboundMediaMetaStore,
    OutcomeWrite,
)
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.utils.redis_typing import eval_script

from .conftest import media_meta_on_fakeredis, put_media_meta


@pytest.fixture(autouse=True)
def _conversations_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")


@pytest.fixture
async def lua_redis(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aioredis.FakeRedis]:
    async with media_meta_on_fakeredis(monkeypatch) as client:
        yield client


@pytest.fixture
def store(lua_redis: aioredis.FakeRedis) -> InboundMediaMetaStore:
    return InboundMediaMetaStore(ConversationsSettings())


async def test_put_get_bind_delete_and_expiry_index(store: InboundMediaMetaStore, lua_redis: aioredis.FakeRedis):
    now = 1000.0
    await put_media_meta(store, "m1", pending=True, bound_record_id=None, expiry_at=now + 900)

    meta = await store.get("m1")
    assert meta is not None
    assert meta.pending is True
    assert meta.size == 42
    assert meta.kind is MediaKind.IMAGE
    assert meta.bound_record_id is None
    # The hash carries NO Redis TTL — the durable index alone drives retention.
    assert await lua_redis.pttl(store.meta_key("m1")) == -1
    assert await store.score("m1") == now + 900

    # bind flips pending and re-scores the expiry member to the record horizon.
    code = await store.bind(
        "m1",
        record_id="msg-A",
        channel_id="web",
        participant_identity="sess-1",
        now=now,
        expiry_at=now + 5000,
        resolved=False,
    )
    assert code == 1
    rebound = await store.get("m1")
    assert rebound is not None
    assert rebound.pending is False
    assert rebound.bound_record_id == "msg-A"
    assert await store.score("m1") == now + 5000

    # get/score on an absent id -> None; due_expiry_ids returns only members scored <= now.
    assert await store.get("absent") is None
    assert await store.score("absent") is None
    await put_media_meta(store, "past", pending=True, bound_record_id=None, expiry_at=now - 1)
    due = await store.due_expiry_ids(now)
    assert "past" in due
    assert "m1" not in due

    # delete DELs the hash AND ZREMs the member.
    await store.delete("m1")
    assert await store.get("m1") is None
    assert await store.score("m1") is None


async def test_put_is_atomic_leaves_nothing_on_script_fault(
    store: InboundMediaMetaStore, lua_redis: aioredis.FakeRedis
):
    # A non-numeric expiry score aborts the whole script at its top guard, before any write.
    with pytest.raises(ResponseError):
        await eval_script(
            lua_redis,
            _MEDIA_PUT_LUA,
            2,
            store.meta_key("m2"),
            store.expiry_key,
            "image/png",
            "42",
            "abc",
            "pic.png",
            "image",
            "inbound-media/m2",
            "1",
            "web",
            "sess-1",
            "",
            "notanumber",
            "m2",
        )
    assert await lua_redis.exists(store.meta_key("m2")) == 0
    assert await store.score("m2") is None


async def test_bind_rescores_the_same_message_and_writes_nothing_for_another_message(store: InboundMediaMetaStore):
    now = 2000.0
    await put_media_meta(store, "m3", pending=True, bound_record_id=None, expiry_at=now + 900)
    assert (
        await store.bind(
            "m3",
            record_id="A",
            channel_id="web",
            participant_identity="sess-1",
            now=now,
            expiry_at=now + 100,
            resolved=False,
        )
        == 1
    )
    # A re-bind to the SAME message returns 0 AND re-scores (not a no-op).
    assert (
        await store.bind(
            "m3",
            record_id="A",
            channel_id="web",
            participant_identity="sess-1",
            now=now,
            expiry_at=now + 999,
            resolved=False,
        )
        == 0
    )
    assert await store.score("m3") == now + 999
    # A bind to a DIFFERENT message, by any visitor, finds it held: nothing written, member unchanged.
    assert (
        await store.bind(
            "m3",
            record_id="B",
            channel_id="web",
            participant_identity="other",
            now=now,
            expiry_at=now + 5,
            resolved=False,
        )
        == 2
    )
    assert await store.score("m3") == now + 999
    meta = await store.get("m3")
    assert meta is not None
    assert (meta.pending, meta.bound_record_id) == (False, "A")


async def test_bind_codes_for_unknown_expired_notowned(store: InboundMediaMetaStore):
    now = 3000.0
    # Absent id.
    assert (
        await store.bind(
            "nope",
            record_id="A",
            channel_id="web",
            participant_identity="s",
            now=now,
            expiry_at=now + 5,
            resolved=False,
        )
        == -1
    )
    # Expired pending (score in the past).
    await put_media_meta(store, "old", pending=True, bound_record_id=None, expiry_at=now - 1)
    assert (
        await store.bind(
            "old",
            record_id="A",
            channel_id="web",
            participant_identity="sess-1",
            now=now,
            expiry_at=now + 5,
            resolved=False,
        )
        == -1
    )
    # Wrong owner.
    await put_media_meta(store, "owned", pending=True, bound_record_id=None, expiry_at=now + 900)
    assert (
        await store.bind(
            "owned",
            record_id="A",
            channel_id="web",
            participant_identity="other",
            now=now,
            expiry_at=now + 5,
            resolved=False,
        )
        == -1
    )


# -- the outcomes of a file's conversions ----------------------------------------------------------

_AT = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


def _result(media_id: str, tool: str = "reader") -> ConversionOutcome:
    return ConversionOutcome(tool=tool, at=_AT, media_id=media_id)


def _failure(error: str) -> ConversionOutcome:
    return ConversionOutcome(tool="reader", at=_AT, error=error)


async def _file(store: InboundMediaMetaStore, media_id: str = "file") -> None:
    await put_media_meta(store, media_id, pending=False, bound_record_id="msg-1", expiry_at=5000.0)


async def _converted(store: InboundMediaMetaStore, media_id: str = "file") -> dict[str, ConversionOutcome]:
    meta = await store.get(media_id)
    assert meta is not None
    return meta.converted


async def test_a_file_holds_one_outcome_per_format_and_none_replaces_another_format_s(store: InboundMediaMetaStore):
    await _file(store)
    assert await _converted(store) == {}

    text, picture = _result("text-1"), _failure("the reader said no")
    assert await store.write_outcome("file", to_format="text/plain", outcome=text) is OutcomeWrite.WRITTEN
    assert await store.write_outcome("file", to_format="image/png", outcome=picture) is OutcomeWrite.WRITTEN

    assert await _converted(store) == {"text/plain": text, "image/png": picture}
    # The write leaves the file's own life as it was.
    assert await store.score("file") == 5000.0


@pytest.mark.parametrize("later", [_result("text-2", tool="other"), _failure("the reader said no")])
async def test_a_result_that_stands_is_replaced_by_nothing(store: InboundMediaMetaStore, later: ConversionOutcome):
    await _file(store)
    first = _result("text-1")
    await store.write_outcome("file", to_format="text/plain", outcome=first)

    assert await store.write_outcome("file", to_format="text/plain", outcome=later) is OutcomeWrite.RESULT_STANDS

    assert await _converted(store) == {"text/plain": first}


@pytest.mark.parametrize("later", [_result("text-2"), _failure("a second time")])
async def test_a_failure_gives_way_to_what_the_next_run_gives(store: InboundMediaMetaStore, later: ConversionOutcome):
    await _file(store)
    await store.write_outcome("file", to_format="text/plain", outcome=_failure("a first time"))

    assert await store.write_outcome("file", to_format="text/plain", outcome=later) is OutcomeWrite.WRITTEN

    assert await _converted(store) == {"text/plain": later}


async def test_no_outcome_is_written_on_a_file_that_is_gone_or_being_removed(
    store: InboundMediaMetaStore, lua_redis: aioredis.FakeRedis
):
    outcome = _result("text-1")
    assert await store.write_outcome("gone", to_format="text/plain", outcome=outcome) is OutcomeWrite.FILE_GONE
    assert await lua_redis.exists(store.meta_key("gone")) == 0

    await put_media_meta(store, "leaving", pending=True, bound_record_id=None, expiry_at=1000.0)
    assert await store.retire("leaving", read_score=1000.0) is True
    assert await store.write_outcome("leaving", to_format="text/plain", outcome=outcome) is OutcomeWrite.FILE_GONE
    assert await _converted(store, "leaving") == {}


async def test_a_file_names_the_results_of_its_outcomes_and_its_delete_gives_them_back(store: InboundMediaMetaStore):
    await _file(store)
    await store.write_outcome("file", to_format="text/plain", outcome=_result("text-1"))
    await store.write_outcome("file", to_format="image/png", outcome=_failure("the reader said no"))

    assert await file_names_result("file", "text-1") is True
    assert await file_names_result("file", "text-2") is False

    assert await store.delete("file") == ("text-1",)
    assert await file_names_result("file", "text-1") is False
    assert await store.delete("file") == ()
