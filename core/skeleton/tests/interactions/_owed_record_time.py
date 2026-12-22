"""Time for the records the machinery owes a park: the wall clock their deadlines read, and its
passing for one record, moved in the store rather than waited for, so no host's speed decides a test."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

# The stored fields of an owed record that hold a wall-clock instant in epoch ms.
_INSTANT_FIELDS = ("deadline_ms", "giveup_since")


def use_one_minute_horizon(monkeypatch, wired: SimpleNamespace) -> None:
    """A one-minute horizon: far longer than a slow host stalls a pass, far shorter than a park's keys live."""
    monkeypatch.setattr(wired.settings, "idle_ttl_seconds", 60)


def now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


async def age_owed_record(
    wired: SimpleNamespace, record_key: str, index_key: str, interaction_id: str, seconds: float
) -> None:
    """Let ``seconds`` pass for ``interaction_id``'s owed record.

    The fake's TTL clock advances first, so a record that ages out is never written again; then
    each stored instant of the record and its due-index score move ``seconds`` into the past.
    """
    wired.fake.advance(seconds)
    shift_ms = round(seconds * 1000)
    fields = await wired.fake.hgetall(record_key)
    moved = {name: str(int(fields[name]) - shift_ms) for name in _INSTANT_FIELDS if name in fields}
    if moved:
        await wired.fake.hset(record_key, mapping=moved)
    score = await wired.fake.zscore(index_key, interaction_id)
    if score is not None:
        # The due index reads scores from 0, the epoch: a score already due stays readable.
        await wired.fake.zadd(index_key, {interaction_id: max(score - shift_ms, 0)})
