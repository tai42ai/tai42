"""One hold of a ``claude_code`` session, the engine a test plays on each relay the holder starts, and its frames."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from typing import Any

from tai42_contract.agent_kinds import (
    BridgeToolDefinition,
    FinalMessage,
    MessageFinalEvent,
    SessionRuntime,
    TurnUsage,
    UsageEvent,
)

from tai42_agents.claude_code import ClaudeCodeKind
from tai42_agents.claude_code.engine.codec import write_up_frame
from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import (
    CLAUDE_AGENT_SDK_VERSION,
    AttachFrame,
    EngineEvent,
    EventFrame,
    FailFrame,
    HelloFrame,
    UpFrame,
)
from tai42_agents.claude_code.kind.delivery import Delivery, DeliveryActs
from tai42_agents.claude_code.kind.home import SessionHome

from ._session_runtime_fake import ENGINE_HOME, FakeExecHandle, FakeSessionRuntime, FakeSessionSandbox
from ._waits import DEADLINE_SECONDS

HELLO = HelloFrame(engine_id="life", sdk_version=CLAUDE_AGENT_SDK_VERSION, state="idle", unanswered=[])
#: The ``attach`` to an engine the log holds nothing of.
NOTHING_LOGGED = AttachFrame(acknowledged=None, turn=None, asks=[], held=[])
#: The exec that looks for an engine's socket before the first relay to it.
LOOK = ["sh", "-c", f"test -S {ENGINE_HOME}/engine.sock"]
#: The exit of a relay whose join no engine accepts.
REFUSED = 3
#: The one tool of a session's reach.
TOOL = BridgeToolDefinition(name="relay_send", description="Send an event", schema={"type": "object"})


class Hold:
    """The hold's runtime, delivery and session home.

    ``acted`` is each frame the kind was handed, ``reports`` each end of the relays it was told of.
    """

    def __init__(self, runtime: FakeSessionRuntime) -> None:
        self.runtime = runtime
        self.acted: list[object] = []
        self.reports: list[tuple[str, str]] = []
        self.act_error: Exception | None = None
        self.session_home = SessionHome()
        self.delivery = Delivery(
            runtime,
            DeliveryActs(
                act=self._act,
                fail=self._fail,
                engine_gone=self._report("engine_gone"),
                relays_failed=self._relays_failed,
                relay_killed=self._relay_killed,
                act_failed=self._report("act_failed"),
            ),
        )

    @property
    def sandbox(self) -> FakeSessionSandbox:
        return self.runtime.sandbox

    async def _act(self, runtime: SessionRuntime, frame: object, frame_id: str) -> None:
        self.acted.append(frame)
        if self.act_error is not None:
            raise self.act_error

    async def _fail(self, runtime: SessionRuntime, frame: FailFrame) -> None:
        await runtime.fail(frame.code, frame.message)

    def _report(self, name: str) -> Callable[[SessionRuntime, object], Coroutine[Any, Any, None]]:
        async def report(runtime: SessionRuntime, cause: object) -> None:
            assert runtime is self.runtime
            self.reports.append((name, str(cause)))

        return report

    async def _relays_failed(self, runtime: SessionRuntime, code: ErrorCode, message: str) -> None:
        assert runtime is self.runtime
        self.reports.append((code, message))

    async def _relay_killed(self, runtime: SessionRuntime, message: str) -> bool:
        self.reports.append(("relay_killed", message))
        return True

    async def relay(self, *frames: UpFrame) -> FakeExecHandle:
        """The next relay the holder starts, with ``frames`` sent on it."""
        handle = await asyncio.wait_for(self.sandbox.started.get(), DEADLINE_SECONDS)
        send(handle, *frames)
        return handle

    async def refuse(self) -> None:
        """No engine accepts the next relay's join."""
        (await self.relay()).exit(REFUSED)


async def next_relay(rt: FakeSessionRuntime) -> FakeExecHandle:
    """The next relay the holder of ``rt`` starts."""
    return await asyncio.wait_for(rt.sandbox.started.get(), DEADLINE_SECONDS)


async def started(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> FakeExecHandle:
    """The relay to the engine that ``kind``'s ``start`` found up, its ``attach`` read."""
    starting = asyncio.create_task(kind.start(rt))
    relay = await next_relay(rt)
    send(relay, HELLO)
    await starting
    assert (await read(relay))["type"] == "attach"
    return relay


def send(handle: FakeExecHandle, *frames: UpFrame) -> None:
    for frame in frames:
        handle.send(write_up_frame(frame, max_body_bytes=10_000, store=lambda path, data: None))


async def read(handle: FakeExecHandle) -> dict[str, Any]:
    """The next down frame the holder wrote, its version apart."""
    data = await asyncio.wait_for(handle.written.get(), DEADLINE_SECONDS)
    body = json.loads(data.split(b"\n", 1)[1])
    assert body.pop("v") == 2
    return body


def run(runtime: FakeSessionRuntime, scenario: Callable[[Hold], Coroutine[Any, Any, None]]) -> None:
    async def main() -> None:
        hold = Hold(runtime)
        try:
            await asyncio.wait_for(scenario(hold), DEADLINE_SECONDS)
        finally:
            await hold.delivery.close()

    asyncio.run(main())


def final(seq: int, turn: int, text: str = "Done") -> EventFrame:
    """The engine's ``message.final`` of ``turn``."""
    return EventFrame(seq=seq, turn=turn, event=EngineEvent(name="message.final", data={"text": text}))


def final_event(text: str, frame_id: str) -> MessageFinalEvent:
    """The ``message.final`` the kind reads of a ``final`` frame."""
    return MessageFinalEvent(data=FinalMessage(text=text), frame_id=frame_id)


def usage(frame_id: str | None, tokens: int | None = None, cost: float | None = None) -> UsageEvent:
    """A turn's ``usage``, ``tokens`` its input's and its output's."""
    return UsageEvent(data=TurnUsage(input_tokens=tokens, output_tokens=tokens, cost_usd=cost), frame_id=frame_id)
