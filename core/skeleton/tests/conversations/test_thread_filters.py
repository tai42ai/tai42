"""The thread-listing filters and the message text search — the bounded post-scans that
back ``?status=``/``?address=`` on the thread listing, ``?q=`` on the transcript, and the
route-scoped ``messages/search`` leg.

No filter has a direct index (the per-status indexes are global over message ids, not
per-route thread ids), so each is an app-side scan bounded by an explicit budget; a page that
spends its budget reports ``truncated`` LOUDLY rather than silently cutting the result.
"""

from __future__ import annotations

import time

import pytest

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.settings import ConversationsSettings

from .conftest import create_record, standing_person

pytestmark = pytest.mark.usefixtures("redis_conversations_backend")

_ROUTE = "line"


def _record(message_id: str, *, created_at: float, thread_id: str, **over) -> ConversationRecord:
    fields = {
        "message_id": message_id,
        "route_name": _ROUTE,
        "door": "channel:twilio",
        "thread_id": thread_id,
        "client_address": thread_id.split(":")[-1],
        "our_identity": "+15550001111",
        "origin": "client",
        "inbound_text": f"inbound {message_id}",
        "answer_status": "answered",
        "answer": f"answer {message_id}",
        "created_at": created_at,
        "updated_at": created_at,
    }
    fields.update(over)
    return ConversationRecord(**fields)  # type: ignore[arg-type]


# -- status filter -----------------------------------------------------------


async def test_the_thread_listing_filters_by_summary_status(line_record_store):
    now = time.time()
    await create_record(line_record_store, _record("d0", created_at=now, thread_id="bridge:line:+1000"))
    await create_record(
        line_record_store,
        _record("f0", created_at=now + 1, thread_id="bridge:line:+2000", delivery_status=DeliveryStatus.FAILED),
    )

    page, _unreadable = await line_record_store.list_route_threads(
        _ROUTE, limit=10, status=frozenset({DeliveryStatus.FAILED})
    )

    assert [thread.thread_id for thread in page.threads] == ["bridge:line:+2000"]
    assert page.total == 1
    assert page.truncated is False


# -- address filter ----------------------------------------------------------


async def test_the_thread_listing_filters_by_address_substring(line_record_store):
    now = time.time()
    await create_record(line_record_store, _record("a0", created_at=now, thread_id="bridge:line:+15550002222"))
    await create_record(line_record_store, _record("a1", created_at=now + 1, thread_id="bridge:line:+15559990000"))

    page, _unreadable = await line_record_store.list_route_threads(_ROUTE, limit=10, address="2222")

    assert [thread.thread_id for thread in page.threads] == ["bridge:line:+15550002222"]
    assert page.total == 1


async def test_the_address_filter_never_matches_a_person_thread(line_record_store, line_record_redis):
    # A person thread carries no address suffix, so it can never satisfy a non-empty address
    # filter — never a false match on the ``@person`` literal.
    line_record_redis.seed_person(standing_person("abc", _ROUTE))
    now = time.time()
    await create_record(line_record_store, _record("p0", created_at=now, thread_id="bridge:@person:abc"))

    page, _unreadable = await line_record_store.list_route_threads(_ROUTE, limit=10, address="abc")

    assert page.threads == []
    assert page.total == 0


async def test_status_and_address_filters_compose(line_record_store):
    now = time.time()
    await create_record(line_record_store, _record("m0", created_at=now, thread_id="bridge:line:+15550002222"))
    await create_record(
        line_record_store,
        _record("m1", created_at=now + 1, thread_id="bridge:line:+15550002200", delivery_status=DeliveryStatus.FAILED),
    )
    await create_record(
        line_record_store,
        _record("m2", created_at=now + 2, thread_id="bridge:line:+15559990000", delivery_status=DeliveryStatus.FAILED),
    )

    page, _unreadable = await line_record_store.list_route_threads(
        _ROUTE, limit=10, status=frozenset({DeliveryStatus.FAILED}), address="2200"
    )

    assert [thread.thread_id for thread in page.threads] == ["bridge:line:+15550002200"]


async def test_a_filtered_listing_pages_over_matches(line_record_store):
    now = time.time()
    for index in range(3):
        await create_record(
            line_record_store,
            _record(
                f"f{index}",
                created_at=now + index,
                thread_id=f"bridge:line:+155500{index}",
                delivery_status=DeliveryStatus.FAILED,
            ),
        )
    await create_record(line_record_store, _record("d0", created_at=now + 9, thread_id="bridge:line:+9999"))

    first, _ = await line_record_store.list_route_threads(_ROUTE, limit=2, status=frozenset({DeliveryStatus.FAILED}))
    second, _ = await line_record_store.list_route_threads(
        _ROUTE, limit=2, after=first.next, status=frozenset({DeliveryStatus.FAILED})
    )

    assert first.total == 3
    assert len(first.threads) == 2
    assert [thread.thread_id for thread in second.threads] == ["bridge:line:+1555000"]


async def test_a_filter_scan_that_spends_its_budget_reports_truncated(line_record_store, monkeypatch):
    monkeypatch.setattr(records_module, "_FILTER_THREAD_SCAN", 2)
    now = time.time()
    # Three candidate threads, none matching, so the scan spends its whole budget without
    # finishing — reported LOUDLY, never a silent short page.
    for index in range(3):
        await create_record(
            line_record_store, _record(f"m{index}", created_at=now + index, thread_id=f"bridge:line:+100{index}")
        )

    page, _unreadable = await line_record_store.list_route_threads(
        _ROUTE, limit=10, status=frozenset({DeliveryStatus.FAILED})
    )

    assert page.truncated is True
    assert page.threads == []


async def test_a_filter_scan_reads_the_route_index_in_bounded_windows(
    line_record_store, line_record_redis, monkeypatch
):
    monkeypatch.setattr(records_module, "_FILTER_SCAN_WINDOW", 2)
    now = time.time()
    for index in range(5):
        await create_record(
            line_record_store, _record(f"m{index}", created_at=now + index, thread_id=f"bridge:line:+100{index}")
        )
    route_key = ConversationsSettings().keyspace.route_threads_key(_ROUTE)
    windows: list[int] = []
    first_window = line_record_redis.zrevrange
    next_window = line_record_redis.zrevrangebyscore

    async def _first(key: str, start: int, end: int, withscores: bool = False) -> list:
        if key == route_key:
            windows.append(end - start + 1)
        return await first_window(key, start, end, withscores)

    async def _next(
        key: str,
        maximum: str | float,
        minimum: str | float,
        start: int | None = None,
        num: int | None = None,
        withscores: bool = False,
    ) -> list:
        if key == route_key and num is not None:
            windows.append(num)
        return await next_window(key, maximum, minimum, start=start, num=num, withscores=withscores)

    monkeypatch.setattr(line_record_redis, "zrevrange", _first)
    monkeypatch.setattr(line_record_redis, "zrevrangebyscore", _next)

    page, _ = await line_record_store.list_route_threads(_ROUTE, limit=10, address="100")

    assert len(page.threads) == 5
    # Every window reads 2: the first from the top, each later one past the last read member's score.
    assert windows == [2, 2, 2]


# -- transcript q search -----------------------------------------------------

_THREAD = "bridge:line:+15550002222"


async def test_a_transcript_q_search_keeps_only_matching_records(line_record_store):
    now = time.time()
    await create_record(line_record_store, _record("m0", created_at=now, thread_id=_THREAD, inbound_text="hello world"))
    await create_record(
        line_record_store, _record("m1", created_at=now + 1, thread_id=_THREAD, inbound_text="a widget please")
    )
    await create_record(
        line_record_store,
        _record("m2", created_at=now + 2, thread_id=_THREAD, inbound_text="ok", answer="your WIDGET is on the way"),
    )

    page, _ = await line_record_store.list_thread_records(_ROUTE, _THREAD, limit=10, q="widget")

    # Case-insensitive, over BOTH inbound text and answer.
    assert [record.message_id for record in page.records] == ["m1", "m2"]
    assert page.total == 2
    assert page.truncated is False


async def test_a_transcript_q_search_with_no_match_is_an_empty_page_not_total_zero_unknown(line_record_store):
    now = time.time()
    await create_record(line_record_store, _record("m0", created_at=now, thread_id=_THREAD, inbound_text="hello"))

    page, _ = await line_record_store.list_thread_records(_ROUTE, _THREAD, limit=10, q="nothing")

    assert page.records == []
    assert page.total == 0


async def test_a_transcript_q_search_reports_truncated_on_budget(line_record_store, monkeypatch):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 2)
    now = time.time()
    for index in range(3):
        await create_record(
            line_record_store,
            _record(f"m{index}", created_at=now + index, thread_id=_THREAD, inbound_text="no match here"),
        )

    page, _ = await line_record_store.list_thread_records(_ROUTE, _THREAD, limit=10, q="widget")

    assert page.truncated is True


async def test_a_transcript_q_search_counts_an_unreadable_member(line_record_store, line_record_redis):
    now = time.time()
    await create_record(
        line_record_store, _record("m0", created_at=now, thread_id=_THREAD, inbound_text="a widget please")
    )
    await create_record(
        line_record_store, _record("m1", created_at=now + 1, thread_id=_THREAD, inbound_text="another widget")
    )
    line_record_redis._hashes.pop(ConversationsSettings().keyspace.record_key("m0"))

    page, unreadable = await line_record_store.list_thread_records(_ROUTE, _THREAD, limit=10, q="widget")

    assert [record.message_id for record in page.records] == ["m1"]
    assert unreadable == 1


# -- route message search ----------------------------------------------------


async def test_search_route_messages_spans_every_thread(line_record_store):
    now = time.time()
    await create_record(
        line_record_store,
        _record("a0", created_at=now, thread_id="bridge:line:+1000", inbound_text="widget for account"),
    )
    await create_record(
        line_record_store, _record("a1", created_at=now + 1, thread_id="bridge:line:+1000", inbound_text="thanks")
    )
    await create_record(
        line_record_store, _record("b0", created_at=now + 2, thread_id="bridge:line:+2000", answer="your widget posted")
    )

    found, _ = await line_record_store.search_route_messages(_ROUTE, limit=10, q="widget")

    assert {record.message_id for record in found.records} == {"a0", "b0"}
    assert found.total == 2
    assert found.truncated is False


async def test_a_match_written_ahead_of_a_route_search_between_pages_repeats_none_and_skips_none(line_record_store):
    now = time.time()
    for index in range(4):
        await create_record(
            line_record_store,
            _record(f"m{index}", created_at=now + index, thread_id=f"bridge:line:+100{index}", inbound_text="widget"),
        )

    first, _ = await line_record_store.search_route_messages(_ROUTE, limit=2, q="widget")
    await create_record(
        line_record_store, _record("m9", created_at=now + 9, thread_id="bridge:line:+1009", inbound_text="widget")
    )
    second, _ = await line_record_store.search_route_messages(_ROUTE, limit=2, after=first.next, q="widget")

    assert [record.message_id for record in first.records] == ["m3", "m2"]
    assert [record.message_id for record in second.records] == ["m1", "m0"]
    assert second.next is None


async def test_search_route_messages_reports_truncated_on_budget(line_record_store, monkeypatch):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 2)
    now = time.time()
    for index in range(3):
        await create_record(
            line_record_store,
            _record(f"m{index}", created_at=now + index, thread_id="bridge:line:+1000", inbound_text="no match"),
        )

    found, _ = await line_record_store.search_route_messages(_ROUTE, limit=10, q="widget")

    assert found.truncated is True


async def test_search_route_messages_skips_a_rowless_member_loudly(line_record_store, line_record_redis, caplog):
    now = time.time()
    await create_record(
        line_record_store, _record("a0", created_at=now, thread_id="bridge:line:+1000", inbound_text="widget one")
    )
    await create_record(
        line_record_store, _record("a1", created_at=now + 1, thread_id="bridge:line:+1000", inbound_text="widget two")
    )
    line_record_redis._hashes.pop(ConversationsSettings().keyspace.record_key("a0"))

    found, unreadable = await line_record_store.search_route_messages(_ROUTE, limit=10, q="widget")

    assert [record.message_id for record in found.records] == ["a1"]
    assert unreadable == 1
    assert "left for the prune pass" in caplog.text


async def test_search_route_messages_bounds_the_thread_dimension_on_empty_indexes(
    line_record_store, line_record_redis, monkeypatch
):
    # A route whose members are stranded in the route index but whose per-thread indexes are
    # momentarily EMPTY spends no record budget, so ONLY a thread-dimension bound stops the
    # outer loop — otherwise it is an unbounded scan that never reports truncation.
    monkeypatch.setattr(records_module, "_FILTER_THREAD_SCAN", 3)
    settings = ConversationsSettings()
    route_key = settings.keyspace.route_threads_key(_ROUTE)
    for index in range(10):
        line_record_redis._zsets.setdefault(route_key, {})[f"bridge:line:+{index}"] = float(index)

    found, _ = await line_record_store.search_route_messages(_ROUTE, limit=10, q="widget")

    assert found.records == []
    assert found.total == 0
    assert found.truncated is True


# -- a scan walks the live index by position ---------------------------------


async def test_a_thread_created_during_a_filtered_scan_is_listed_once(line_record_store, monkeypatch):
    monkeypatch.setattr(records_module, "_FILTER_SCAN_WINDOW", 2)
    now = time.time()
    for index in range(4):
        await create_record(
            line_record_store, _record(f"m{index}", created_at=now + index, thread_id=f"bridge:line:+100{index}")
        )
    summarize = type(line_record_store)._thread_summary
    calls = 0

    async def _summary_then_create(self, r, route_name, thread_id, *, last_activity_at):
        nonlocal calls
        calls += 1
        if calls == 2:
            await create_record(self, _record("m9", created_at=now + 9, thread_id="bridge:line:+1009"))
        return await summarize(self, r, route_name, thread_id, last_activity_at=last_activity_at)

    monkeypatch.setattr(type(line_record_store), "_thread_summary", _summary_then_create)

    page, _ = await line_record_store.list_route_threads(_ROUTE, limit=10, address="+100")

    assert [thread.thread_id for thread in page.threads] == [f"bridge:line:+100{index}" for index in (3, 2, 1, 0)]
    assert page.total == 4


async def test_a_record_written_during_a_transcript_q_search_is_matched_once(line_record_store, monkeypatch):
    monkeypatch.setattr(records_module, "_FILTER_SCAN_WINDOW", 2)
    now = time.time()
    for index in range(4):
        await create_record(
            line_record_store, _record(f"m{index}", created_at=now + index, thread_id=_THREAD, inbound_text="widget")
        )
    load = type(line_record_store)._load_searched_record
    calls = 0

    async def _load_then_write(self, r, message_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            await create_record(self, _record("m9", created_at=now + 9, thread_id=_THREAD, inbound_text="widget"))
        return await load(self, r, message_id)

    monkeypatch.setattr(type(line_record_store), "_load_searched_record", _load_then_write)

    page, _ = await line_record_store.list_thread_records(_ROUTE, _THREAD, limit=10, newest_first=True, q="widget")

    assert [record.message_id for record in page.records] == ["m3", "m2", "m1", "m0"]
    assert page.total == 4


async def test_a_thread_created_during_a_route_search_is_scanned_once(line_record_store, monkeypatch):
    monkeypatch.setattr(records_module, "_FILTER_SCAN_WINDOW", 2)
    now = time.time()
    for index in range(4):
        await create_record(
            line_record_store,
            _record(f"m{index}", created_at=now + index, thread_id=f"bridge:line:+100{index}", inbound_text="widget"),
        )
    scan = type(line_record_store)._scan_thread_for_matches
    calls = 0

    async def _scan_then_create(self, r, route_name, thread_id, needle, record_budget):
        nonlocal calls
        calls += 1
        if calls == 2:
            await create_record(
                self, _record("m9", created_at=now + 9, thread_id="bridge:line:+1009", inbound_text="widget")
            )
        return await scan(self, r, route_name, thread_id, needle, record_budget)

    monkeypatch.setattr(type(line_record_store), "_scan_thread_for_matches", _scan_then_create)

    found, _ = await line_record_store.search_route_messages(_ROUTE, limit=10, q="widget")

    assert [record.message_id for record in found.records] == ["m3", "m2", "m1", "m0"]
    assert found.total == 4
