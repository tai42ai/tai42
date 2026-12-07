"""On every served MCP transport, the session's server-to-client stream is never counted against the drain budget.

The assembled app runs under uvicorn on a loopback port and the pinned SDK's own clients
hold a session open on each transport door: the main streamable-HTTP endpoint, a
streamable-HTTP sub-MCP mount, the main SSE transport and an SSE sub-MCP mount. The
session's stream (the streamable-HTTP standalone GET, the SSE session GET) never finishes
on its own, so while the session idles the generation counts nothing in flight, and a
reload's retire neither waits its budget on the stream nor reports it. A POST on the same
path stays counted. A reload driven by a call of the session records that call as its
driver, so the retire defers and the reload answers at once, on every door.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tests.app import _reload_drive_state

from tai42_skeleton.app import epoch as epoch_mod
from tai42_skeleton.app.epoch import current_epoch

from ._deferred_retire_tail import deferred_tails_finished
from ._drain_report import DRAIN_ERROR, drain_errors
from ._served_app import (
    ADMIN_KEY,
    IGNORE_UNCLOSED_SSE_READER,
    MCP_CALL_TIMEOUT_S,
    RELOAD_SWAP_BOUND_S,
    REQUEST_TIMEOUT_S,
    ResponseLog,
    bearer,
    logging_client_factory,
    served_process,
)
from ._served_reload_drive import (
    DRAIN_BUDGET_S,
    drain_budget,
    in_flight_settled_at,
    reload_drive_door_url,
    reload_from_outside_any_session,
)

pytestmark = [
    pytest.mark.usefixtures(served_process.__name__, drain_budget.__name__),
    IGNORE_UNCLOSED_SSE_READER,
]

# A held tool call answers only once the test releases it: after the in-flight settle (2), a
# second session's open (REQUEST_TIMEOUT_S), the reload's rebuild and swap (RELOAD_SWAP_BOUND_S)
# and the wait for the drain's report (WAIT_TIMEOUT_S).
HELD_CALL_TIMEOUT_S = 2 + REQUEST_TIMEOUT_S + RELOAD_SWAP_BOUND_S + WAIT_TIMEOUT_S
DOORS = ["streamable-main", "streamable-mount", "sse-main", "sse-mount"]


@asynccontextmanager
async def _session(url: str, *, call_timeout: float = MCP_CALL_TIMEOUT_S) -> AsyncIterator[ClientSession]:
    """An initialised SDK client session at ``url`` whose server-to-client stream the server has opened.

    ``call_timeout`` is the session's read timeout: a call unanswered by then fails with the
    SDK's named timeout error. A streamable-HTTP POST's HTTP read bound stays above it.
    """
    log = ResponseLog()
    factory = logging_client_factory(log)
    read_timeout = timedelta(seconds=call_timeout)
    if url.endswith("/sse"):
        async with (
            sse_client(url, headers=bearer(ADMIN_KEY), timeout=REQUEST_TIMEOUT_S, httpx_client_factory=factory) as (
                read,
                write,
            ),
            ClientSession(read, write, read_timeout_seconds=read_timeout) as session,
        ):
            await session.initialize()
            await session.list_tools()
            yield session
        return
    # The HTTP read bound stays above the session's: the SDK's streamable-HTTP client ends a
    # POST whose HTTP read times out without telling the caller, so that call would wait unbounded.
    client = factory(
        headers=bearer(ADMIN_KEY), timeout=httpx.Timeout(REQUEST_TIMEOUT_S, read=call_timeout + REQUEST_TIMEOUT_S)
    )
    async with (
        client,
        streamable_http_client(url, http_client=client) as (read, write, _session_id),
        ClientSession(read, write, read_timeout_seconds=read_timeout) as session,
    ):
        await session.initialize()
        await session.list_tools()
        # The SDK client opens its standalone GET stream after ``initialized``; wait until
        # the server has answered it (the stream is then admitted and open).
        async with asyncio.timeout(REQUEST_TIMEOUT_S):
            while not log.get_streams():
                await asyncio.sleep(0.01)
        yield session


@pytest.fixture
def retires_ended(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """One entry per retire of a swapped-out generation that ended inside its reload."""
    ended: list[None] = []
    retire = epoch_mod.retire_epoch

    async def _recorded(*args: object, **kwargs: object) -> None:
        try:
            await retire(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            ended.append(None)

    monkeypatch.setattr(epoch_mod, "retire_epoch", _recorded)
    return ended


async def _until_set_while_running(event: asyncio.Event, call: asyncio.Task[object], bound: float, what: str) -> None:
    """Wait for ``event`` while ``call`` runs: a call that ends first, or ``bound`` seconds passing, fails the test."""
    waiter = asyncio.ensure_future(event.wait())
    try:
        await asyncio.wait({waiter, call}, timeout=bound, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
    if event.is_set():
        return
    if call.done():
        outcome = call.exception() if call.exception() is not None else call.result()
        pytest.fail(f"the call ended before {what}: {outcome!r}")
    pytest.fail(f"{what} did not happen within {bound} s")


@pytest.mark.parametrize("door", DOORS)
async def test_an_idle_sessions_stream_is_not_in_flight_and_a_reload_does_not_wait_on_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, retires_ended: list[None], door: str
) -> None:
    async with reload_drive_door_url(monkeypatch, door) as url, _session(url) as session:
        assert await in_flight_settled_at(0) == 0, "the idle session's stream is counted against the drain"
        with caplog.at_level(logging.ERROR):
            await reload_from_outside_any_session()
        assert len(retires_ended) == 1
        # A retire that waited on the session's stream runs out its drain budget and reports it.
        assert drain_errors(caplog) == []
        if not door.startswith("sse"):
            # The retire terminated the streamable session; its next call reads the documented break.
            with pytest.raises(McpError, match="Session terminated"):
                await session.list_tools()


@pytest.mark.parametrize("door", DOORS)
async def test_a_reload_driven_by_a_session_call_answers_at_once_and_reports_no_straggler(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, retires_ended: list[None], door: str
) -> None:
    _reload_drive_state.reset()
    with caplog.at_level(logging.ERROR):
        async with reload_drive_door_url(monkeypatch, door) as url:
            async with _session(url) as session:
                result = await session.call_tool("drive_reload", {})
                assert not result.isError, result
                observed = result.structuredContent
                assert observed is not None
                assert observed["engaged"] is True, f"the reload recorded no driver on {door}"
                # A retire that drained inside its driver runs out its drain budget and reports it, asserted below.
                assert len(retires_ended) == 1
                await deferred_tails_finished(DRAIN_BUDGET_S * 10)
            await asyncio.sleep(DRAIN_BUDGET_S)
    assert drain_errors(caplog) == []


async def test_a_held_call_stays_counted_beside_the_exempt_stream_and_answers_before_the_close(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A tool call held past the drain budget is the one straggler the drain reports (never the
    stream), and its reply is delivered on its own POST while the driver keeps the transports open."""
    state = _reload_drive_state.reset(hold_driver=True)
    with caplog.at_level(logging.ERROR):
        async with (
            reload_drive_door_url(monkeypatch, "streamable-main") as url,
            _session(url, call_timeout=HELD_CALL_TIMEOUT_S) as held_session,
        ):
            boot = current_epoch()
            held = asyncio.create_task(held_session.call_tool("held_call", {}))
            await _until_set_while_running(state.held_started, held, REQUEST_TIMEOUT_S, "the held call started")
            assert await in_flight_settled_at(1) == 1, "only the held call's POST is in flight"
            async with _session(url, call_timeout=HELD_CALL_TIMEOUT_S) as driving_session:
                driving = asyncio.create_task(driving_session.call_tool("drive_reload", {}))
                await _until_set_while_running(
                    state.driver_swapped, driving, MCP_CALL_TIMEOUT_S, "the driven reload swapped"
                )
                # The retire's tail drains the held call for the budget, then reports it.
                await poll_until(lambda: bool(drain_errors(caplog)))
                assert drain_errors(caplog) == [f"epoch {boot.number} retire: 1 unit(s) of work {DRAIN_ERROR}"]
                state.release_held.set()
                held_result = await held
                assert not held_result.isError, held_result
                assert held_result.structuredContent == {"result": "released"}
                state.release_driver.set()
                driving_result = await driving
                assert not driving_result.isError, driving_result
                await deferred_tails_finished(DRAIN_BUDGET_S * 10)
            assert boot.in_flight == 0
    assert len(drain_errors(caplog)) == 1
