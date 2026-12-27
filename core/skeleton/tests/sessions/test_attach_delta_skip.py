"""The attach's skip of a live delta whose message has ended on this connection.

Its final, its turn's or its work's end, or the session's end, matched by ``turn`` and ``work_id`` alike.

A delta carries the ``seq`` of the newest logged event when it was sent, so its message's final has a greater one.
A delta of the reasoning is skipped as a delta of the message is, and neither's frame carries an ``id`` line.
A close logged while a quiet read replays the log is sent before the attach ends.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tai42_skeleton.sessions import attach as attach_module
from tai42_skeleton.sessions.attach import _Attach
from tai42_skeleton.sessions.log import LoggedEvent

DELTAS = pytest.mark.parametrize("delta", ["message.delta", "reasoning.delta"])


def _frame(
    seq: int | None, turn: int, event: str, work_id: str | None = None, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    frame: dict[str, Any] = {
        "seq": seq,
        "session_id": "s1",
        "turn": turn,
        "at": "t",
        "event": event,
        "data": data or {},
    }
    if work_id is not None:
        frame["work_id"] = work_id
    return frame


async def _live_delta(attach: _Attach, delta: str, seq: int, turn: int, work_id: str | None = None) -> list[str]:
    fields = {"frame": json.dumps(_frame(None, turn, delta, work_id)), "seq": str(seq), "delta": "1"}
    return [sent async for sent in attach.entry(fields)]


async def _live_event(attach: _Attach, seq: int, turn: int, event: str, work_id: str | None = None) -> list[str]:
    fields = {"frame": json.dumps(_frame(seq, turn, event, work_id)), "seq": str(seq)}
    return [sent async for sent in attach.entry(fields)]


@DELTAS
async def test_a_work_s_final_ends_none_of_the_turn_s_own_deltas_nor_another_work_s(delta: str) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(1, 1, "message.final", "w1")) is not None

    assert len(await _live_delta(attach, delta, 0, 1)) == 1
    assert len(await _live_delta(attach, delta, 0, 1, "w2")) == 1
    assert await _live_delta(attach, delta, 0, 1, "w1") == []


@DELTAS
async def test_the_turn_s_own_final_ends_its_own_deltas_and_none_of_a_work_s(delta: str) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(1, 1, "message.final")) is not None

    assert await _live_delta(attach, delta, 0, 1) == []
    assert len(await _live_delta(attach, delta, 0, 1, "w1")) == 1
    assert len(await _live_delta(attach, delta, 0, 2)) == 1


@DELTAS
@pytest.mark.parametrize("work_id", [None, "w1"])
async def test_each_message_of_a_turn_streams_its_deltas_live(delta: str, work_id: str | None) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)

    for seq in (0, 1, 2):
        assert len(await _live_delta(attach, delta, seq, 1, work_id)) == 1
        assert len(await _live_event(attach, seq + 1, 1, "message.final", work_id)) == 1


@DELTAS
async def test_a_turn_s_later_message_streams_live_beside_a_work_s(delta: str) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert len(await _live_event(attach, 1, 1, "message.final")) == 1

    assert len(await _live_delta(attach, delta, 1, 1)) == 1
    assert len(await _live_delta(attach, delta, 1, 1, "w1")) == 1
    assert len(await _live_event(attach, 2, 1, "message.final", "w1")) == 1
    # Sent before the work's final was logged, and added to the stream after it.
    assert len(await _live_delta(attach, delta, 1, 1)) == 1
    assert len(await _live_delta(attach, delta, 2, 1)) == 1
    assert len(await _live_delta(attach, delta, 2, 1, "w1")) == 1


@DELTAS
async def test_a_delta_met_after_the_replay_sent_its_final_is_skipped_and_the_next_message_s_is_sent(
    monkeypatch: pytest.MonkeyPatch, delta: str
) -> None:
    log = [
        LoggedEvent("s1", seq, 1, datetime.now(UTC), event, {})
        for seq, event in enumerate(("turn.started", "message.final", "message.final", "usage"), start=1)
    ]

    async def read_events_after(session_id: str, after: int) -> list[LoggedEvent]:
        return log[after:]

    monkeypatch.setattr(attach_module, "read_events_after", read_events_after)
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert len([sent async for sent in attach.replay()]) == 4

    assert await _live_delta(attach, delta, 1, 1) == []
    assert await _live_delta(attach, delta, 2, 1) == []
    assert len(await _live_delta(attach, delta, 3, 1)) == 1


@DELTAS
async def test_a_live_delta_s_frame_carries_no_id_line(delta: str) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)

    (sent,) = await _live_delta(attach, delta, 0, 1)

    assert sent.splitlines()[0] == f"event: {delta}"
    assert not any(line.startswith("id:") for line in sent.splitlines())


@DELTAS
async def test_the_turn_s_end_sent_ends_its_own_message_s_deltas_and_none_of_a_work_s_nor_the_next_turn_s(
    delta: str,
) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(2, 1, "turn.ended")) is not None

    assert await _live_delta(attach, delta, 1, 1) == []
    assert len(await _live_delta(attach, delta, 1, 1, "w1")) == 1
    assert len(await _live_delta(attach, delta, 2, 2)) == 1


@DELTAS
@pytest.mark.parametrize("end", ["background.finished", "background.lost"])
async def test_a_work_s_end_sent_ends_its_message_s_deltas_and_none_of_the_turn_s_own_nor_another_work_s(
    delta: str, end: str
) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(2, 1, end, "w1", data={"work_id": "w1"})) is not None

    assert await _live_delta(attach, delta, 1, 1, "w1") == []
    assert len(await _live_delta(attach, delta, 1, 1)) == 1
    assert len(await _live_delta(attach, delta, 1, 1, "w2")) == 1


@DELTAS
@pytest.mark.parametrize("end", ["session.failed", "session.closed", "session.expired"])
async def test_the_session_s_end_sent_ends_every_message_s_deltas_and_none_of_a_later_turn_s(
    delta: str, end: str
) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(3, 0, end)) is not None

    assert await _live_delta(attach, delta, 2, 1) == []
    assert await _live_delta(attach, delta, 2, 1, "w1") == []
    assert len(await _live_delta(attach, delta, 3, 2)) == 1


@DELTAS
async def test_a_delta_of_a_turn_the_replay_sent_stopped_inside_its_message_is_skipped(
    monkeypatch: pytest.MonkeyPatch, delta: str
) -> None:
    log = [
        LoggedEvent("s1", 1, 1, datetime.now(UTC), "turn.started", {}),
        LoggedEvent("s1", 2, 1, datetime.now(UTC), "turn.ended", {"stopped": True}),
    ]

    async def read_events_after(session_id: str, after: int) -> list[LoggedEvent]:
        return log[after:]

    monkeypatch.setattr(attach_module, "read_events_after", read_events_after)
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert len([sent async for sent in attach.replay()]) == 2

    assert await _live_delta(attach, delta, 1, 1) == []
    assert len(await _live_delta(attach, delta, 2, 2)) == 1


async def test_a_close_logged_during_the_replay_of_a_quiet_read_is_sent_before_the_attach_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log: list[LoggedEvent] = []
    record = SimpleNamespace(id="s1", state="idle")

    async def not_moved_past(key: str, position: str) -> bool:
        return False

    async def quiet(key: str, position: str, block_seconds: float) -> list[Any]:
        return []

    async def closed_after_the_read(session_id: str, after: int) -> list[LoggedEvent]:
        events = log[after:]
        if record.state != "closed":
            log.append(LoggedEvent("s1", 1, 0, datetime.now(UTC), "session.closed", {}))
            record.state = "closed"
        return events

    async def read_record(session_id: str) -> Any:
        return SimpleNamespace(id="s1", state=record.state)

    monkeypatch.setattr(attach_module, "stream_moved_past", not_moved_past)
    monkeypatch.setattr(attach_module, "read_stream", quiet)
    monkeypatch.setattr(attach_module, "read_events_after", closed_after_the_read)
    monkeypatch.setattr(attach_module, "read_record", read_record)
    attach = _Attach(cast(Any, record), 0)

    frames: list[str] = []
    ended = False
    while not ended:
        sent, ended = await attach.live(0.01)
        frames += sent

    assert [frame for frame in frames if "event: session.closed" in frame] != []
