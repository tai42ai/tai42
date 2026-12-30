"""``list_changed`` broadcast infrastructure.

FastMCP has no notify-all helper and no on-disconnect hook, so the skeleton owns
the active-session registry and the per-session broadcast. These tests drive the
registry directly.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import logging
import weakref

import anyio
import pytest
from mcp.server.models import InitializationOptions
from mcp.server.session import ServerSession
from mcp.shared.message import SessionMessage
from mcp.types import ServerCapabilities
from tai42_kit.time_testing import WAIT_TIMEOUT_S, wait_reached

from tai42_skeleton.app.sessions import SessionRegistry, SessionTrackingMiddleware

from .._fakes.client_sessions import StalledSession, notices_sent


class _FakeSession:
    """Records which per-session list-changed method fired. ``fail`` makes every
    send raise, standing in for a dead session."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    async def _emit(self, name: str) -> None:
        if self.fail:
            raise RuntimeError("dead session")
        self.calls.append(name)

    async def send_tool_list_changed(self) -> None:
        await self._emit("tool")

    async def send_prompt_list_changed(self) -> None:
        await self._emit("prompt")

    async def send_resource_list_changed(self) -> None:
        await self._emit("resource")


def test_emit_maps_singular_kind_to_plural_and_reaches_every_session():
    reg = SessionRegistry()
    a, b = _FakeSession(), _FakeSession()

    async def go() -> None:
        reg.track(a)
        reg.track(b)
        await reg.emit_list_changed("tool")
        await notices_sent(reg)

    asyncio.run(go())
    assert a.calls == ["tool"]
    assert b.calls == ["tool"]


def test_emit_only_fires_the_requested_kind():
    reg = SessionRegistry()
    s = _FakeSession()

    async def go() -> None:
        reg.track(s)
        await reg.emit_list_changed("prompt")
        await reg.emit_list_changed("resource")
        await notices_sent(reg)

    asyncio.run(go())
    assert s.calls == ["prompt", "resource"]


def test_emit_unknown_kind_raises():
    reg = SessionRegistry()

    async def go() -> None:
        await reg.emit_list_changed("preset")

    with pytest.raises(ValueError, match="Unknown list_changed kind"):
        asyncio.run(go())


def test_dead_session_is_pruned_and_broadcast_continues(caplog):
    reg = SessionRegistry()
    dead, live = _FakeSession(fail=True), _FakeSession()

    async def go() -> None:
        reg.track(dead)
        reg.track(live)
        await reg.emit_list_changed("tool")
        await notices_sent(reg)

    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.app.sessions"):
        asyncio.run(go())
    # The live session still received the notification (prune-and-continue, not
    # abort), and the dead session was removed from the registry, its failure logged.
    assert live.calls == ["tool"]
    assert reg.active_count() == 1
    assert [str(r.exc_info[1]) for r in caplog.records if r.exc_info] == ["dead session"]


async def test_a_client_that_reads_nothing_holds_neither_the_emit_nor_another_client():
    reg = SessionRegistry()
    stalled, live = StalledSession(), _FakeSession()
    reg.track(stalled)
    reg.track(live)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await reg.emit_list_changed("tool")
        await reg.emit_list_changed("tool")
        await wait_reached(stalled.asked, "the notice to the client that reads nothing")
    assert live.calls == ["tool", "tool"]
    assert stalled.told == 0
    stalled.reads.set()
    await notices_sent(reg)
    assert stalled.told == 2


async def test_a_waiting_notice_keeps_nothing_of_the_context_that_started_it():
    reg = SessionRegistry()
    stalled = StalledSession()
    reg.track(stalled)
    current: contextvars.ContextVar[_FakeSession] = contextvars.ContextVar("current")

    async def change() -> weakref.ref[_FakeSession]:
        caller = _FakeSession()
        current.set(caller)
        await reg.emit_list_changed("tool")
        return weakref.ref(caller)

    caller = await asyncio.create_task(change())
    await wait_reached(stalled.asked, "the notice to the client that reads nothing")
    # The step the ended task woke still holds that task, and with it its context.
    await asyncio.sleep(0)
    gc.collect()
    assert caller() is None
    assert stalled.told == 0
    stalled.reads.set()
    await notices_sent(reg)


async def test_a_session_gets_its_notices_in_the_order_of_the_changes():
    reg = SessionRegistry()
    to_server, from_client = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    to_client, from_server = anyio.create_memory_object_stream[SessionMessage](0)
    options = InitializationOptions(server_name="s", server_version="1", capabilities=ServerCapabilities())
    kinds = ["tool", "prompt", "resource", "tool", "resource", "prompt"]
    async with (
        asyncio.timeout(WAIT_TIMEOUT_S),
        to_server,
        from_client,
        to_client,
        from_server,
        ServerSession(from_client, to_client, options) as session,
    ):
        reg.track(session)
        for kind in kinds:
            await reg.emit_list_changed(kind)
        # The client reads nothing until every notice waits for it.
        await anyio.wait_all_tasks_blocked()
        read = [(await from_server.receive()).message.model_dump()["method"] for _ in kinds]
        await notices_sent(reg)
    assert read == [f"notifications/{kind}s/list_changed" for kind in kinds]


def test_tracking_middleware_registers_the_session():
    reg = SessionRegistry()
    mw = SessionTrackingMiddleware(reg)
    session = _FakeSession()

    class _Ctx:
        pass

    fastmcp_ctx = _Ctx()
    fastmcp_ctx.session = session  # type: ignore[attr-defined]

    class _MwCtx:
        fastmcp_context = fastmcp_ctx

    seen: list[str] = []

    async def call_next(_ctx):
        seen.append("next")
        return "result"

    async def go():
        return await mw.on_message(_MwCtx(), call_next)  # type: ignore[arg-type]

    result = asyncio.run(go())
    assert result == "result"
    assert seen == ["next"]
    assert reg.active_count() == 1
