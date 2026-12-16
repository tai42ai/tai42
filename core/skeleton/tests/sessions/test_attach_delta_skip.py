"""The attach's skip of a live delta whose ``message.final`` it sent: matched by ``turn`` and ``work_id`` alike.

A delta of the reasoning is skipped as a delta of the message is, and neither's frame carries an ``id`` line.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tai42_skeleton.sessions.attach import _Attach

DELTAS = pytest.mark.parametrize("delta", ["message.delta", "reasoning.delta"])


def _frame(seq: int | None, turn: int, event: str, work_id: str | None = None) -> dict[str, Any]:
    frame: dict[str, Any] = {"seq": seq, "session_id": "s1", "turn": turn, "at": "t", "event": event, "data": {}}
    if work_id is not None:
        frame["work_id"] = work_id
    return frame


async def _live_delta(attach: _Attach, delta: str, seq: int, turn: int, work_id: str | None = None) -> list[str]:
    fields = {"frame": json.dumps(_frame(None, turn, delta, work_id)), "seq": str(seq), "delta": "1"}
    return [sent async for sent in attach.entry(fields)]


@DELTAS
async def test_a_work_s_final_ends_none_of_the_turn_s_own_deltas_nor_another_work_s(delta: str) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(1, 1, "message.final", "w1")) is not None

    assert len(await _live_delta(attach, delta, 1, 1)) == 1
    assert len(await _live_delta(attach, delta, 1, 1, "w2")) == 1
    assert await _live_delta(attach, delta, 1, 1, "w1") == []


@DELTAS
async def test_the_turn_s_own_final_ends_its_own_deltas_and_none_of_a_work_s(delta: str) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)
    assert await attach.send(_frame(1, 1, "message.final")) is not None

    assert await _live_delta(attach, delta, 1, 1) == []
    assert len(await _live_delta(attach, delta, 1, 1, "w1")) == 1
    assert len(await _live_delta(attach, delta, 1, 2)) == 1


@DELTAS
async def test_a_live_delta_s_frame_carries_no_id_line(delta: str) -> None:
    attach = _Attach(cast(Any, SimpleNamespace(id="s1")), 0)

    (sent,) = await _live_delta(attach, delta, 0, 1)

    assert sent.splitlines()[0] == f"event: {delta}"
    assert not any(line.startswith("id:") for line in sent.splitlines())
