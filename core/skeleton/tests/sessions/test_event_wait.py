"""A door's wait on a session's log, offline: which stream blocks read the log again, how a wait ends, and a block that
outlasts the connection's socket timeout."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.sessions import event_wait, streams
from tai42_skeleton.sessions.event_wait import (
    WaitBoundPassedError,
    WaitSessionRemovedError,
    first_event_after,
    wait_on_session_log,
)
from tai42_skeleton.sessions.log import READ_LIMIT, LoggedEvent

_LOGGED = {"seq": "4", "frame": "{}"}
_DELTA = {"seq": "4", "delta": "1", "frame": "{}"}


class _Stream:
    """A live stream whose blocks bring the given entries in turn, and a session record present while ``present``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *blocks: list[dict[str, str]]) -> None:
        self.blocks = list(blocks)
        self.present = True
        self.positions: list[str] = []

        async def stream_position(key: str) -> str:
            return "0-0"

        async def read_stream(key: str, position: str, block_seconds: float) -> list[tuple[str, dict[str, str]]]:
            self.positions.append(position)
            fields = self.blocks.pop(0) if self.blocks else []
            return [(f"{len(self.positions)}-0", entry) for entry in fields]

        async def read_record(session_id: str) -> object | None:
            return object() if self.present else None

        monkeypatch.setattr(event_wait, "stream_position", stream_position)
        monkeypatch.setattr(event_wait, "read_stream", read_stream)
        monkeypatch.setattr(event_wait, "read_record", read_record)


class _Reads:
    """A read that answers on its ``answers_on``-th call, counting its calls."""

    def __init__(self, answers_on: int | None) -> None:
        self.calls = 0
        self.answers_on = answers_on

    async def __call__(self) -> str | None:
        self.calls += 1
        return "answer" if self.calls == self.answers_on else None


async def test_a_read_that_answers_at_once_blocks_on_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _Stream(monkeypatch)
    read = _Reads(answers_on=1)
    assert await wait_on_session_log("s1", read) == "answer"
    assert (read.calls, stream.positions) == (1, [])


async def test_a_block_of_deltas_alone_reads_nothing_and_a_logged_entry_reads_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = _Stream(monkeypatch, [_DELTA, _DELTA], [_DELTA], [_DELTA, _LOGGED])
    read = _Reads(answers_on=2)
    assert await wait_on_session_log("s1", read) == "answer"
    assert read.calls == 2
    assert stream.positions == ["0-0", "1-0", "2-0"]


async def test_a_block_that_brings_nothing_reads_again(monkeypatch: pytest.MonkeyPatch) -> None:
    _Stream(monkeypatch, [])
    read = _Reads(answers_on=2)
    assert await wait_on_session_log("s1", read) == "answer"


async def test_a_session_removed_while_the_wait_runs_ends_it(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _Stream(monkeypatch, [])
    stream.present = False
    with pytest.raises(WaitSessionRemovedError, match=r"^session s1 does not exist$"):
        await wait_on_session_log("s1", _Reads(answers_on=None))


async def test_a_bounded_wait_ends_once_its_bound_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    blocks: list[float] = []

    async def read_stream(key: str, position: str, block_seconds: float) -> list[Any]:
        blocks.append(block_seconds)
        now[0] += block_seconds
        return []

    monkeypatch.setenv("TAI_SESSIONS_STREAM_BLOCK_SECONDS", "5")
    _Stream(monkeypatch)
    monkeypatch.setattr(event_wait, "read_stream", read_stream)
    monkeypatch.setattr(event_wait, "time", SimpleNamespace(monotonic=lambda: now[0]))
    with pytest.raises(WaitBoundPassedError):
        await wait_on_session_log("s1", _Reads(answers_on=None), bound_seconds=0.05)
    assert blocks == [0.05]


async def test_an_ending_event_past_one_page_of_the_log_is_answered_without_a_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = datetime.now(UTC)
    log = [LoggedEvent("s1", seq, 1, at, "passed", {}, None) for seq in range(1, READ_LIMIT + 1)]
    log.append(LoggedEvent("s1", READ_LIMIT + 1, 1, at, "ending", {}, None))

    async def read_events_after(session_id: str, after: int, *, limit: int = READ_LIMIT) -> list[LoggedEvent]:
        return [event for event in log if event.seq is not None and event.seq > after][:limit]

    stream = _Stream(monkeypatch)
    monkeypatch.setattr(event_wait, "read_events_after", read_events_after)
    answer = await first_event_after("s1", 0, lambda event: event.event == "ending")
    assert (answer.seq, stream.positions) == (READ_LIMIT + 1, [])


async def test_a_block_longer_than_the_socket_timeout_is_a_read_on_its_own_connection_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken: list[tuple[float | None, bool]] = []

    class _Redis:
        def __init__(self, socket_timeout: float | None) -> None:
            self.socket_timeout = socket_timeout

        async def xread(self, positions: dict[str, str], *, block: int, count: int) -> list[Any]:
            if self.socket_timeout is not None and block / 1000 >= self.socket_timeout:
                raise TimeoutError("Timeout reading from the socket")
            return []

    @asynccontextmanager
    async def client_ctx(client: object, settings: Any, *, fresh: bool = False) -> AsyncIterator[_Redis]:
        taken.append((settings.socket_timeout, fresh))
        yield _Redis(settings.socket_timeout)

    monkeypatch.setenv("TAI_SESSIONS_REDIS_URL", "redis://127.0.0.1:6379/0")
    monkeypatch.setenv("TAI_SESSIONS_SOCKET_TIMEOUT", "2")
    reset_all_settings()
    monkeypatch.setattr(streams, "client_ctx", client_ctx)
    assert streams.sessions_settings().redis.socket_timeout == 2

    assert await streams.read_stream("tai42:session:s1:events", "0-0", 5) == []
    assert taken == [(None, True)]
