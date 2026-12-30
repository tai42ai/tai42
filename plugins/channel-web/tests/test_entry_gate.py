"""The route entry gate — the explicit flag, hashed multi-use codes (mint/get/list/
revoke), the glob-escaped SCAN, the per-bucket count of wrong codes, and the admission that reads it."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from tai42_channel_web.routes.entry_admission import _entry_gate_outcome
from tai42_channel_web.store.entry_gate import (
    EntryCode,
    check_entry_code,
    count_wrong_entry,
    entry_attempts_spent,
    get_entry_code,
    is_gate_enabled,
    list_entry_codes,
    mint_entry_code,
    revoke_entry_code,
    set_gate,
)

from .conftest import IDENTITY, OTHER_IDENTITY, FakeRedis, build_request

pytestmark = pytest.mark.usefixtures("web_env")

_GATE_KEY = f"channel:web:entry_gate:{IDENTITY}"


async def test_gate_flag_is_explicit(fake_redis: FakeRedis):
    # An ungated route reads False; the flag is set explicitly and read back True.
    assert await is_gate_enabled(IDENTITY) is False
    await set_gate(IDENTITY, True)
    assert fake_redis.store[_GATE_KEY] == "1"
    assert await is_gate_enabled(IDENTITY) is True
    await set_gate(IDENTITY, False)
    assert _GATE_KEY not in fake_redis.store
    assert await is_gate_enabled(IDENTITY) is False


async def test_mint_stores_only_the_hash_and_returns_the_raw_code_once(fake_redis: FakeRedis):
    raw_code, code_id = await mint_entry_code(IDENTITY, "spring launch", None)
    assert code_id == hashlib.sha256(raw_code.encode()).hexdigest()
    key = f"channel:web:entry_code:{IDENTITY}:{code_id}"
    # The raw code is never at rest — only its hash keys the record.
    assert raw_code not in json.dumps(fake_redis.store)
    stored = json.loads(fake_redis.store[key])
    assert stored["label"] == "spring launch"
    assert stored["expires_at"] is None
    # No expiry -> no TTL.
    assert key not in fake_redis.ttls


async def test_mint_with_an_expiry_sets_a_ttl(fake_redis: FakeRedis):
    expires_at = datetime.now(UTC) + timedelta(hours=1)
    _, code_id = await mint_entry_code(IDENTITY, None, expires_at)
    key = f"channel:web:entry_code:{IDENTITY}:{code_id}"
    assert json.loads(fake_redis.store[key])["expires_at"] == expires_at.isoformat()
    assert 3500 <= fake_redis.ttls[key] <= 3600


async def test_mint_refuses_a_past_expiry(fake_redis: FakeRedis):
    with pytest.raises(ValueError, match="not in the future"):
        await mint_entry_code(IDENTITY, None, datetime.now(UTC) - timedelta(seconds=1))


async def test_check_entry_code_is_liveness_by_hash(fake_redis: FakeRedis):
    raw_code, _ = await mint_entry_code(IDENTITY, None, None)
    assert await check_entry_code(IDENTITY, raw_code) is True
    assert await check_entry_code(IDENTITY, "not-the-code") is False
    # A live code is scoped to its own route — the same raw value is unknown elsewhere.
    assert await check_entry_code(OTHER_IDENTITY, raw_code) is False


async def test_get_and_list_expose_metadata_never_the_raw_code(fake_redis: FakeRedis):
    raw_code, code_id = await mint_entry_code(IDENTITY, "launch", None)
    fetched = await get_entry_code(IDENTITY, code_id)
    assert fetched is not None
    assert fetched == EntryCode(code_id=code_id, label="launch", created_at=fetched.created_at, expires_at=None)
    listed = await list_entry_codes(IDENTITY)
    assert [code.code_id for code in listed] == [code_id]
    assert raw_code not in json.dumps([code.__dict__ for code in listed])


async def test_revoke_kills_the_code_and_reports_whether_it_existed(fake_redis: FakeRedis):
    raw_code, code_id = await mint_entry_code(IDENTITY, None, None)
    assert await revoke_entry_code(IDENTITY, code_id) is True
    assert await check_entry_code(IDENTITY, raw_code) is False
    # A second revoke of the same id finds nothing.
    assert await revoke_entry_code(IDENTITY, code_id) is False


async def test_deleting_every_code_leaves_the_gate_closed(fake_redis: FakeRedis):
    # The gate flag is EXPLICIT: revoking the last code does not silently reopen the
    # route — it stays gated, and now unreachable until a code is minted.
    await set_gate(IDENTITY, True)
    _, code_id = await mint_entry_code(IDENTITY, None, None)
    await revoke_entry_code(IDENTITY, code_id)
    assert await is_gate_enabled(IDENTITY) is True
    assert await list_entry_codes(IDENTITY) == []


async def test_list_escapes_a_glob_metachar_identity(fake_redis: FakeRedis):
    # ``_clean_identity`` admits Redis glob metacharacters; an unescaped ``*`` in the
    # SCAN pattern would match every sibling identity's keys. The escape keeps the
    # segment literal, so a ``*`` identity matches only its OWN codes.
    _, star_code = await mint_entry_code("*", None, None)
    await mint_entry_code("site-alpha", None, None)
    await mint_entry_code("site-beta", None, None)
    listed = await list_entry_codes("*")
    assert [code.code_id for code in listed] == [star_code]


async def test_list_is_ordered_oldest_first_whatever_the_scan_order(fake_redis: FakeRedis):
    for code_id, created_at in (("b", "2026-03-01"), ("d", "2026-01-01"), ("c", "2026-02-01"), ("a", "2026-02-01")):
        fake_redis.store[f"channel:web:entry_code:{IDENTITY}:{code_id}"] = json.dumps(
            {"label": None, "created_at": f"{created_at}T00:00:00+00:00", "expires_at": None}
        )
    assert [code.code_id for code in await list_entry_codes(IDENTITY)] == ["d", "a", "c", "b"]


async def test_the_cap_of_wrong_codes_spends_the_window(fake_redis: FakeRedis):
    bucket = "net-1.2.3.4"
    spent = []
    # The default cap is 10 per window.
    for _ in range(10):
        spent.append(await entry_attempts_spent(bucket))
        await count_wrong_entry(bucket)
    assert spent == [False] * 10
    assert await entry_attempts_spent(bucket) is True
    assert fake_redis.ttls[f"channel:web:entry_throttle:{bucket}"] == 300


async def test_the_count_is_per_bucket(fake_redis: FakeRedis):
    for _ in range(10):
        await count_wrong_entry("net-a")
    assert await entry_attempts_spent("net-a") is True
    # A different bucket has its own budget.
    assert await entry_attempts_spent("net-b") is False


async def test_a_connection_lost_during_the_count_leaves_no_counter_without_an_end(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    async def lost(*args: object, **kwargs: object) -> bool:
        raise ConnectionError("connection lost")

    monkeypatch.setattr(fake_redis, "expire", lost)
    with pytest.raises(ConnectionError, match="connection lost"):
        await count_wrong_entry("net-a")
    assert set(fake_redis.store) == set(fake_redis.ttls)


async def test_a_later_wrong_code_does_not_move_the_end_of_the_window(fake_redis: FakeRedis):
    key = "channel:web:entry_throttle:net-a"
    await count_wrong_entry("net-a")
    fake_redis.ttls[key] = 60
    await count_wrong_entry("net-a")
    assert fake_redis.ttls[key] == 60


async def test_every_right_code_from_one_address_enters(fake_redis: FakeRedis):
    await set_gate(IDENTITY, True)
    raw_code, _ = await mint_entry_code(IDENTITY, None, None)
    # Three times the default cap, all from one client bucket.
    outcomes = [await _entry_gate_outcome(build_request(), IDENTITY, raw_code) for _ in range(30)]
    assert outcomes == [None] * 30


async def test_right_codes_between_wrong_ones_spend_nothing(fake_redis: FakeRedis):
    await set_gate(IDENTITY, True)
    raw_code, _ = await mint_entry_code(IDENTITY, None, None)
    for _ in range(10):
        assert await _entry_gate_outcome(build_request(), IDENTITY, raw_code) is None
        assert await _entry_gate_outcome(build_request(), IDENTITY, "nope") == "unknown"
    # At the cap every code is refused, a right one among them.
    assert await _entry_gate_outcome(build_request(), IDENTITY, "nope") == "throttled"
    assert await _entry_gate_outcome(build_request(), IDENTITY, raw_code) == "throttled"


async def test_a_missing_code_spends_nothing(fake_redis: FakeRedis):
    await set_gate(IDENTITY, True)
    raw_code, _ = await mint_entry_code(IDENTITY, None, None)
    for _ in range(11):
        assert await _entry_gate_outcome(build_request(), IDENTITY, None) == "missing"
    assert await _entry_gate_outcome(build_request(), IDENTITY, raw_code) is None
