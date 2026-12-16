"""A neutral kind whose engine is a script the actor's tests set: what each call does, and what it was asked."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from itertools import count
from typing import Any

from pydantic import BaseModel, ConfigDict
from tai42_contract.agent_kinds import (
    Acknowledged,
    AskOutcome,
    BackgroundStartedEvent,
    BridgeCallResult,
    ConnectionEntry,
    ConnectionsSetting,
    EngineState,
    FinalMessage,
    KindCapabilities,
    KindEvent,
    MessageDeltaEvent,
    MessageFinalEvent,
    MessageText,
    ResolvedInput,
    RewindResult,
    SessionRuntime,
    ShutdownResult,
    TurnUsage,
    UsageEvent,
    WorkStarted,
)
from tai42_contract.sandbox.base import SessionSandbox
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions import AgentTemplate, SessionRecord
from tai42_kit.time_testing import park_until, poll_until


class ScriptSettings(BaseModel):
    """No settings."""

    model_config = ConfigDict(extra="forbid")


class ScriptedKind:
    """A kind whose every call is recorded; a turn echoes its input, held open while ``hold_turn`` is clear.

    A shutdown is recorded when called and returns once ``hold_shutdown`` is set; a fork likewise once ``hold_fork``
    is set, and a start once ``hold_start`` is set, recording ``start held`` while it waits. A start, a fork or a
    rewind with its ``<call>_fails`` set fails the session through the runtime from a task of the kind's own, awaits
    it, records how the task ended (``written`` where it returned) and returns, or raises where its
    ``<call>_raises_after_fail`` is set. A start or a fork with its ``<call>_fails_from_a_listener`` set starts a
    listener task of the kind's own that fails the session through the runtime once ``hold_listener`` is set — a start
    at its end, a fork before its hold: the call awaits the listener's ``fail`` before it goes on where
    ``listener_runs_before_the_call_returns`` is set, else the listener runs at the first wait after it. Each listener
    is kept in ``listeners``.

    A turn makes the ``bridge_calls`` set before it, each ``(call_id, tool, arguments)``, before its hold; with
    ``bridge_wait`` set it waits that many seconds at most for each, the id of each it stopped waiting for kept in
    ``bridge_waits_ended``.
    With ``ask_in_turn`` set a turn raises that ask through ``rt.ask`` before its bridge calls, its id kept in
    ``asked``; every ask's end handed to ``answer`` is kept in ``answers``.
    """

    capabilities = KindCapabilities()
    kind_settings_schema = ScriptSettings
    skills_path = ".skills"
    signin_connector: str | None = None
    signin_fallback_setting: str | None = None
    connections_setting: ConnectionsSetting | None = None
    state_lifetime_seconds: Callable[[], int] | None = None

    def __init__(self, name: str) -> None:
        self.name = name
        self.credential_settings: list[str] = []
        self.calls: list[str] = []
        self.inputs: list[ResolvedInput] = []
        self.hold_turn = asyncio.Event()
        self.hold_turn.set()
        self.hold_shutdown = asyncio.Event()
        self.hold_shutdown.set()
        self.hold_fork = asyncio.Event()
        self.hold_fork.set()
        self.hold_start = asyncio.Event()
        self.hold_start.set()
        self.start_raises: str | None = None
        self.start_fails: tuple[str, str] | None = None
        self.start_raises_after_fail: str | None = None
        self.start_fails_from_a_listener: dict[str, str] | None = None
        self.listener_runs_before_the_call_returns = False
        self.hold_listener = asyncio.Event()
        self.hold_listener.set()
        self.listeners: list[asyncio.Task[None]] = []
        self.build_raises: str | None = None
        self.fork_raises: str | None = None
        self.fork_fails: tuple[str, str] | None = None
        self.fork_fails_from_a_listener: dict[str, str] | None = None
        self.fork_raises_after_fail: str | None = None
        self.rewind_fails: tuple[str, str] | None = None
        self.rewind_raises_after_fail: str | None = None
        self.shutdown_failure: str | None = None
        self.start_work: str | None = None
        self.removed: list[str] = []
        self.runtime: SessionRuntime | None = None
        self.listed: list[list[str]] = []
        self.credentials_seen: list[list[str]] = []
        self.entries_seen: list[list[ConnectionEntry]] = []
        self.bridge_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.bridge_results: list[BridgeCallResult] = []
        self.bridge_wait: float | None = None
        self.bridge_waits_ended: list[str] = []
        self.ask_in_turn: dict[str, Any] | None = None
        self.asked: list[str] = []
        self.answers: list[tuple[str, AskOutcome]] = []
        self._frames = count(1)
        self.remove: Callable[[SessionRecord], Awaitable[None]] | None = self._remove

    async def _remove(self, record: SessionRecord) -> None:
        self.removed.append(record.id)

    def engine_hosts(self) -> list[str]:
        return []

    def _frame(self) -> str:
        return f"f{next(self._frames)}"

    def environment(self, template: AgentTemplate) -> PreparedEnvironment:
        return PreparedEnvironment(image="scripted:1", home_path="/home/scripted")

    async def build(self, rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        self.calls.append(f"build {template.version} after {[document.version for document in previous]}")
        if self.build_raises is not None:
            raise RuntimeError(self.build_raises)
        await rt.sandbox.put_file("AGENTS.md", template.instructions.encode())

    async def start(self, rt: SessionRuntime) -> None:
        self.calls.append("start")
        self.runtime = rt
        if not self.hold_start.is_set():
            self.calls.append("start held")
            await park_until(self.hold_start)
        if self.start_raises is not None:
            raise RuntimeError(self.start_raises)
        if self.start_fails is not None:
            await self._fail_from_a_task(rt, "start", self.start_fails, self.start_raises_after_fail)
        if self.start_fails_from_a_listener is not None:
            await self._fail_from_a_listener(rt, self.start_fails_from_a_listener)

    async def _fail_from_a_listener(self, rt: SessionRuntime, failure: dict[str, str]) -> None:
        listener = asyncio.create_task(self._listen(rt, failure))
        self.listeners.append(listener)
        if self.listener_runs_before_the_call_returns:
            await poll_until(listener.done)

    async def _listen(self, rt: SessionRuntime, failure: dict[str, str]) -> None:
        await park_until(self.hold_listener)
        await rt.fail(**failure)

    async def _fail_from_a_task(
        self, rt: SessionRuntime, call: str, failure: tuple[str, str], raises_after: str | None
    ) -> None:
        failing = asyncio.create_task(rt.fail(*failure))
        await poll_until(failing.done)
        failed = failing.exception()
        self.calls.append(f"{call} fail {'written' if failed is None else type(failed).__name__}")
        if raises_after is not None:
            raise RuntimeError(raises_after)

    async def place_credentials(self, rt: SessionRuntime) -> None:
        self.calls.append("place")
        self.credentials_seen.append(sorted(rt.credentials))
        self.entries_seen.append(list(rt.connection_entries))

    async def attach(self, rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        self.calls.append(f"attach {acknowledged.frame_id}")
        return "gone"

    async def turn(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        self.calls.append(f"turn {turn_input.text}")
        self.inputs.append(turn_input)
        self.listed.append([tool.name for tool in await rt.bridge.list()])
        yield MessageDeltaEvent(frame_id=self._frame(), data=MessageText(text="echo"))
        if self.ask_in_turn is not None:
            self.asked.append(await rt.ask(**self.ask_in_turn, frame_id=self._frame()))
        for call_id, tool, arguments in self.bridge_calls:
            try:
                self.bridge_results.append(
                    await asyncio.wait_for(rt.bridge.call(call_id, tool, arguments), self.bridge_wait)
                )
            except TimeoutError:
                self.bridge_waits_ended.append(call_id)
        await park_until(self.hold_turn)
        if self.start_work is not None:
            yield BackgroundStartedEvent(frame_id=self._frame(), data=WorkStarted(work_id=self.start_work, label="w"))
        yield MessageFinalEvent(frame_id=self._frame(), data=FinalMessage(text=f"echo: {turn_input.text}"))
        yield UsageEvent(frame_id=self._frame(), data=TurnUsage(input_tokens=3, output_tokens=5, cost_usd=0.25))

    async def answer(self, rt: SessionRuntime, ask_id: str, outcome: AskOutcome) -> None:
        self.calls.append(f"answer {ask_id}")
        self.answers.append((ask_id, outcome))

    async def interrupt(self, rt: SessionRuntime) -> None:
        self.calls.append("interrupt")
        self.hold_turn.set()

    async def fork(self, rt: SessionRuntime, source: SessionSandbox, turn: int | None) -> None:
        self.calls.append(f"fork {turn} from {source.policy.egress}")
        if self.fork_fails_from_a_listener is not None:
            await self._fail_from_a_listener(rt, self.fork_fails_from_a_listener)
        await park_until(self.hold_fork)
        if self.fork_raises is not None:
            raise RuntimeError(self.fork_raises)
        if self.fork_fails is not None:
            await self._fail_from_a_task(rt, "fork", self.fork_fails, self.fork_raises_after_fail)

    async def rewind(self, rt: SessionRuntime, turn: int) -> RewindResult:
        self.calls.append(f"rewind {turn}")
        if self.rewind_fails is not None:
            await self._fail_from_a_task(rt, "rewind", self.rewind_fails, self.rewind_raises_after_fail)
        return RewindResult(files_restored=True)

    async def shutdown(self, rt: SessionRuntime) -> ShutdownResult:
        self.calls.append("shutdown")
        await park_until(self.hold_shutdown)
        return ShutdownResult(failure=self.shutdown_failure)


__all__ = ["ScriptSettings", "ScriptedKind"]
