"""The attach's skip of a live delta whose ``message.final`` it sent: matched by ``turn`` and ``work_id`` alike."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

from tai42_skeleton.sessions.attach import _Attach


def _frame(seq: int | None, turn: int, event: str, work_id: str | None = None) -> dict[str, Any]:
    frame: dict[str, Any] = {"seq": seq, "session_id": "s1", "turn": turn, "at": "t", "event": event, "data": {}}
    if work_id is not None:
        frame["work_id"] = work_id
    return frame


async def _live_delta(attach: _Attach, seq: int, turn: int, work_id: str | None = None) -> list[str]:
    fields = {"frame": json.dumps(_frame(None, turn, "message.delta", work_id)), "seq": str(seq), "delta": "1"}
    return [sent async for sent in attach.entry(fields)]


async def test_a_work_s_final_ends_none_of_the_turn_s_own_deltas_nor_another_work_s() -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(1, 1, "message.final", "w1")) is not None

    assert len(await _live_delta(attach, 1, 1)) == 1
    assert len(await _live_delta(attach, 1, 1, "w2")) == 1
    assert await _live_delta(attach, 1, 1, "w1") == []


async def test_the_turn_s_own_final_ends_its_own_deltas_and_none_of_a_work_s() -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(1, 1, "message.final")) is not None

    assert await _live_delta(attach, 1, 1) == []
    assert len(await _live_delta(attach, 1, 1, "w1")) == 1
    assert len(await _live_delta(attach, 1, 2)) == 1
