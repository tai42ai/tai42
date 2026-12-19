"""The attach: the log replayed, a resume after ``Last-Event-ID``, the live stream joined, an idle keepalive.

Every logged frame carries its ``seq``; across the replay and the live join each appears once, in order. A delta,
``message.delta`` or ``reasoning.delta``, reaches the live stream alone: it carries no ``seq`` and no replay holds it.
Each frame of an open work's event carries its ``work_id`` and a turn's own none, so a work's ``message.final`` in the
replay ends none of the turn's own deltas after the join.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from tai42_e2e.session_log import event, events, frames
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.engine import WORK_WORDS

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_a_resume_after_last_event_id_replays_the_log_after_it_and_nothing_else(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    for text in ("one", "two"):
        await api.post(f"/api/sessions/{session_id}/input", json={"text": text})
        await state(api, session_id, "idle")
    history = await events(api, session_id)
    seqs = [frame["seq"] for frame in history]
    assert seqs == list(range(seqs[0], seqs[0] + len(seqs)))
    middle = len(history) // 2
    resumed = frames(
        await api.sse_until_idle(
            f"/api/sessions/{session_id}/events", headers={"Last-Event-ID": str(history[middle]["seq"])}
        )
    )
    assert resumed == history[middle + 1 :]
    await close(api, session_id)


async def test_an_attach_during_a_turn_joins_the_live_stream_with_nothing_lost_or_sent_twice(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")
    joined = asyncio.Event()
    reading = asyncio.ensure_future(
        api.sse_until_event(f"/api/sessions/{session_id}/events", "turn.ended", reading=joined)
    )
    await asyncio.wait_for(joined.wait(), timeout=30)
    await api.post(f"/api/sessions/{session_id}/stop", json={})
    attached = frames(await asyncio.wait_for(reading, timeout=30))
    logged = await events(api, session_id)
    ended = next(index for index, frame in enumerate(logged) if frame["event"] == "turn.ended")
    assert attached == logged[: ended + 1]
    await close(api, session_id)


@pytest.mark.parametrize(("setting", "delta"), [("deltas", "message.delta"), ("reasoning", "reasoning.delta")])
async def test_a_delta_reaches_the_live_attach_and_is_never_replayed(
    sessions_stack: TaiStack, uniq: Callable[[str], str], setting: str, delta: str
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True, setting: True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "streamed in words"})
    await event(api, session_id, "turn.started")
    joined = asyncio.Event()
    reading = asyncio.ensure_future(
        api.sse_until_event(f"/api/sessions/{session_id}/events", "turn.ended", reading=joined)
    )
    await asyncio.wait_for(joined.wait(), timeout=30)
    await api.post(f"/api/sessions/{session_id}/stop", json={})
    attached = frames(await asyncio.wait_for(reading, timeout=30))
    deltas = [frame for frame in attached if frame["event"] == delta]
    (final,) = [frame for frame in attached if frame["event"] == "message.final"]
    assert [frame["data"]["text"] for frame in deltas] == final["data"]["text"].split(" ")
    assert {(frame["seq"], frame["turn"]) for frame in deltas} == {(None, 1)}
    assert attached.index(deltas[-1]) < attached.index(final)

    logged = await events(api, session_id)
    assert delta not in [frame["event"] for frame in logged]
    ended = next(index for index, frame in enumerate(logged) if frame["event"] == "turn.ended")
    assert [frame for frame in attached if frame["event"] != delta] == logged[: ended + 1]
    resumed = frames(
        await api.sse_until_idle(f"/api/sessions/{session_id}/events", headers={"Last-Event-ID": str(logged[0]["seq"])})
    )
    assert delta not in [frame["event"] for frame in resumed]
    await close(api, session_id)


async def test_a_work_s_final_in_the_replay_ends_none_of_the_turn_s_own_deltas_and_each_frame_names_its_work(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"hold": True, "deltas": True, "worded_work": "before"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "streamed in words"})
    await event(api, session_id, "usage")
    joined = asyncio.Event()
    reading = asyncio.ensure_future(
        api.sse_until_event(f"/api/sessions/{session_id}/events", "turn.ended", reading=joined)
    )
    await asyncio.wait_for(joined.wait(), timeout=30)
    await api.post(f"/api/sessions/{session_id}/stop", json={})
    attached = frames(await asyncio.wait_for(reading, timeout=30))

    (started,) = [frame for frame in attached if frame["event"] == "background.started"]
    work_id = started["data"]["work_id"]
    worked = [(frame["event"], frame["work_id"]) for frame in attached if "work_id" in frame]
    assert worked == [("message.final", work_id), ("usage", work_id)]
    finals = [frame for frame in attached if frame["event"] == "message.final"]
    assert [frame["data"]["text"] for frame in finals] == [WORK_WORDS, "echo: streamed in words"]
    deltas = [frame for frame in attached if frame["event"] == "message.delta"]
    assert [frame["data"]["text"] for frame in deltas] == ["echo:", "streamed", "in", "words"]
    assert attached.index(finals[0]) < attached.index(deltas[0])
    await close(api, session_id)


async def test_an_idle_attach_reads_a_keepalive_and_no_event(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    newest = (await events(api, session_id))[-1]["seq"]
    idle = await api.sse_until_idle(f"/api/sessions/{session_id}/events", headers={"Last-Event-ID": str(newest)})
    assert frames(idle) == []
    await close(api, session_id)
