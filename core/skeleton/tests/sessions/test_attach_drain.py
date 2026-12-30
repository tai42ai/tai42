"""A session's open attach stream is no work its generation's retire waits for."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_kit.time_testing import park_until, wait_reached
from tests.app._admitted_request import served_request

from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.sessions import attach as attach_module
from tai42_skeleton.sessions.attach import attach_frames
from tai42_skeleton.sessions.log import LoggedEvent


@pytest.fixture
def one_event_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session whose log holds one event and whose live stream is at its start."""
    log = [LoggedEvent("s1", 1, 1, datetime.now(UTC), "turn.started", {})]

    async def stream_position(key: str) -> str:
        return "0-0"

    async def read_events_after(session_id: str, after: int) -> list[LoggedEvent]:
        return log[after:]

    monkeypatch.setattr(attach_module, "stream_position", stream_position)
    monkeypatch.setattr(attach_module, "read_events_after", read_events_after)


@pytest.mark.usefixtures("one_event_logged")
async def test_an_open_attach_does_not_count_in_its_generation_s_drain() -> None:
    epoch = Epoch(number=0)
    first_frame_sent, reader_leaves = asyncio.Event(), asyncio.Event()
    record = cast(Any, SimpleNamespace(id="s1", state="open"))

    async def _attached() -> None:
        assert epoch.in_flight == 1
        frames: AsyncIterator[str] = attach_frames(cast(Any, None), record, 0)
        await anext(frames)
        first_frame_sent.set()
        await park_until(reader_leaves)

    request = served_request(epoch, _attached)
    await wait_reached(first_frame_sent, "the attach's first frame")
    assert not request.done()
    assert epoch.in_flight == 0

    reader_leaves.set()
    await request
    assert epoch.in_flight == 0
