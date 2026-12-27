"""The stale-thread listing: one contract on every registered checkpoint store, answered by its own ledger.

A store whose waiting horizon is not its key TTL lists every thread whose newest checkpoint (in any
namespace) is older than its waiting retention — the declared one, else the default — before ``now``;
a store whose waiting horizon is its key TTL holds no thread past it and lists none. The stores that
need no backend run in the unit pass; real Redis and Postgres run in the ``integration`` pass.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from tai42_kit.llm.checkpoint import ThreadRetention, checkpoint_provider, checkpoint_provider_facts
from tai42_kit.llm.checkpoint.checkpoint_registry import CheckpointRegistry
from tai42_kit.llm.checkpoint.envelope import KIT_ENVELOPE_ID

from ._checkpoint_store_params import checkpoint_store_conn_string, checkpoint_store_params

pytestmark = pytest.mark.usefixtures("noop_monitoring")

_METADATA: dict[str, Any] = {"source": "input", "step": 0, "parents": {}}


@pytest.fixture(params=checkpoint_store_params())
async def store(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[tuple[str, Any, Any]]:
    """``(provider, saver, ledger)`` of one registered store, built through the checkpoint registry."""
    provider = request.param
    conn_string = checkpoint_store_conn_string(provider, tmp_path)
    registry = CheckpointRegistry()
    try:
        saver = await registry.get_checkpointer(provider, conn_string)
        ledger = await registry.ledger(provider, conn_string)
        yield provider, saver, ledger
    finally:
        await registry.close_all()


async def _put(saver: Any, thread_id: str, ts: datetime, *, namespace: str = "") -> None:
    checkpoint = empty_checkpoint()
    checkpoint["ts"] = ts.isoformat()
    config: Any = {"configurable": {"thread_id": thread_id, "checkpoint_ns": namespace}}
    await saver.aput(config, checkpoint, _METADATA, {})


async def _cleanup(saver: Any, ledger: Any, thread_ids: Sequence[str]) -> None:
    for thread_id in thread_ids:
        await saver.adelete_thread(thread_id)
    await ledger.forget(list(thread_ids))


async def test_a_store_lists_the_threads_past_their_waiting_horizon(store: tuple[str, Any, Any]) -> None:
    provider, saver, ledger = store
    run = uuid.uuid4().hex[:10]
    old, fresh, revived, nested, declared_short, declared_long = (
        f"stale-{name}-{run}" for name in ("old", "fresh", "revived", "nested", "short", "long")
    )
    mine = {old, fresh, revived, nested, declared_short, declared_long}
    now = datetime.now(UTC)
    try:
        await _put(saver, old, now - timedelta(hours=4))
        await _put(saver, old, now - timedelta(hours=3))
        await _put(saver, fresh, now - timedelta(minutes=5))
        await _put(saver, revived, now - timedelta(hours=6))
        await _put(saver, revived, now - timedelta(minutes=1))
        await _put(saver, nested, now - timedelta(hours=3))
        await _put(saver, nested, now - timedelta(minutes=5), namespace="child")
        await _put(saver, declared_short, now - timedelta(minutes=5))
        await _put(saver, declared_long, now - timedelta(minutes=50))
        await ledger.start([declared_short], ThreadRetention(waiting_minutes=2, finished_minutes=1))
        await ledger.start([declared_long], ThreadRetention(waiting_minutes=55, finished_minutes=1))

        expected = (
            [] if checkpoint_provider_facts(provider).retention == "native_ttl" else sorted([old, declared_short])
        )
        for default_minutes in (60, 30):
            listed = await ledger.stale_threads(saver, now=now, default_minutes=default_minutes)
            assert listed == sorted(listed)
            assert [thread_id for thread_id in listed if thread_id in mine] == expected
    finally:
        await _cleanup(saver, ledger, sorted(mine))


@pytest.mark.parametrize(
    "marker",
    [
        {"lc": 2, "type": "constructor", "id": list(KIT_ENVELOPE_ID), "args": ["ref", "no digest"]},
        {"lc": 1, "type": "constructor", "id": ["nowhere", "Missing"], "kwargs": {}},
        {"__bytes__": "not base64"},
        {"__send__": True, "node": "n", "arg": 1},
    ],
    ids=["envelope", "constructor", "bytes", "send"],
)
async def test_a_thread_holding_data_shaped_as_a_stored_marker_stops_no_listing(
    store: tuple[str, Any, Any], marker: dict[str, Any]
) -> None:
    _provider, saver, ledger = store
    now = datetime.now(UTC)
    thread_id = f"stale-marker-{uuid.uuid4().hex[:10]}"
    config: Any = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    checkpoint = empty_checkpoint()
    checkpoint["ts"] = (now - timedelta(hours=3)).isoformat()
    version = saver.get_next_version(None, None)
    checkpoint["channel_values"] = {"data": marker}
    checkpoint["channel_versions"] = {"data": version}
    try:
        await saver.aput(config, checkpoint, _METADATA, {"data": version})
        await _put(saver, f"{thread_id}-other", now - timedelta(hours=3))
        listed = await ledger.stale_threads(saver, now=now, default_minutes=60)
        if checkpoint_provider_facts(_provider).retention != "native_ttl":
            assert {thread_id, f"{thread_id}-other"} <= set(listed)
        assert (await saver.aget_tuple(config)).checkpoint["channel_values"] == {"data": marker}
    finally:
        await _cleanup(saver, ledger, [thread_id, f"{thread_id}-other"])


async def test_a_thread_holding_data_shaped_as_a_reference_beside_a_shared_value_stops_no_listing(
    store: tuple[str, Any, Any],
) -> None:
    """The shared value has the listing resolve the thread's references; the data is none of them."""
    _provider, saver, ledger = store
    now = datetime.now(UTC)
    thread_id = f"stale-reference-{uuid.uuid4().hex[:10]}"
    config: Any = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    values: dict[str, Any] = {
        "data": {"lc": 2, "type": "constructor", "id": list(KIT_ENVELOPE_ID), "args": ["ref", ["ab" * 32, 9, []]]},
        "large": "a" * 200_000,
    }
    checkpoint = empty_checkpoint()
    checkpoint["ts"] = (now - timedelta(hours=3)).isoformat()
    version = saver.get_next_version(None, None)
    checkpoint["channel_values"] = values
    checkpoint["channel_versions"] = {"data": version, "large": version}
    try:
        await saver.aput(config, checkpoint, _METADATA, dict.fromkeys(values, version))
        await _put(saver, f"{thread_id}-other", now - timedelta(hours=3))
        listed = await ledger.stale_threads(saver, now=now, default_minutes=60)
        if checkpoint_provider_facts(_provider).retention != "native_ttl":
            assert {thread_id, f"{thread_id}-other"} <= set(listed)
        assert (await saver.aget_tuple(config)).checkpoint["channel_values"] == values
    finally:
        await _cleanup(saver, ledger, [thread_id, f"{thread_id}-other"])


async def test_a_naive_now_is_refused(store: tuple[str, Any, Any]) -> None:
    _provider, saver, ledger = store
    with pytest.raises(ValueError, match="timezone-aware"):
        await ledger.stale_threads(saver, now=datetime.now(UTC).replace(tzinfo=None), default_minutes=60)


async def test_the_walk_pages_the_declared_lookup_and_sorts_the_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_kit.llm.checkpoint.ledger import stale_threads_by_walk

    # The process's one in-memory store, empty.
    monkeypatch.setattr(checkpoint_provider("memory"), "_store", None)
    registry = CheckpointRegistry()
    try:
        saver = await registry.get_checkpointer("memory", None)
        ledger = await registry.ledger("memory", None)
        now = datetime.now(UTC)
        thread_ids = [f"walk-{i:04d}" for i in range(2500)]
        for thread_id in reversed(thread_ids):
            await _put(saver, thread_id, now - timedelta(minutes=10))
        short = thread_ids[::2]
        await ledger.start(short, ThreadRetention(waiting_minutes=5, finished_minutes=1))
        pages: list[int] = []

        async def _declared_waiting(page: Sequence[str]) -> dict[str, int]:
            pages.append(len(page))
            return await ledger.declared_waiting(page)

        listed = await stale_threads_by_walk(saver, _declared_waiting, now=now, default_minutes=60)

        assert listed == sorted(short)
        assert pages == [1000, 1000, 500]
    finally:
        await registry.close_all()
