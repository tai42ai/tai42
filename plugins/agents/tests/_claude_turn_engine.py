"""One engine life around a ``TurnDrive``: a scripted Claude Code process, the frames sent, and doubles of its seams."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from claude_agent_sdk import ClaudeAgentOptions, TaskNotificationMessage, TaskStartedMessage, TaskUpdatedMessage

from tai42_agents.claude_code.engine.delivery import Delivery, NumberedFrame
from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    Absent,
    Attachment,
    EngineEvent,
    EngineTurnFrame,
    EventFrame,
    FiguresFrame,
    FrameError,
    InterruptFrame,
    ReachTool,
    TurnDoneFrame,
    TurnFrame,
    TurnInput,
    TurnOpenedFrame,
)
from tai42_agents.claude_code.engine.turn_drive import TurnDrive
from tai42_agents.claude_code.engine.turns_ledger import TurnsLedger

from ._claude_sdk_fake import PATIENCE_SECONDS, Queried, ScriptedClaude
from ._claude_sdk_frames import Frame, state_changed


class RecordedDelivery(Delivery):
    """A delivery that keeps each frame sent, in order."""

    def __init__(self, workspace: Path) -> None:
        super().__init__(engine_id="life", max_body_bytes=100_000, workspace=workspace)
        self.sent: list[NumberedFrame] = []

    def send[F: NumberedFrame](self, build: Callable[[int], F]) -> F:
        frame = super().send(build)
        self.sent.append(frame)
        return frame


@dataclass(frozen=True)
class Bound:
    turn: int
    work_id: str | Absent = ABSENT


@dataclass(frozen=True)
class WorkEvent:
    binding: Bound
    event: EngineEvent


class ScriptedWork:
    """The open works, by the task messages read: each backgrounded task is one until its notification."""

    def __init__(self) -> None:
        self.read_in: list[tuple[str, str, int | None]] = []
        self._open: dict[str, Bound] = {}
        self._parents: dict[str, str | None] = {}

    async def read(
        self, message: TaskStartedMessage | TaskUpdatedMessage | TaskNotificationMessage, turn_in_flight: int | None
    ) -> list[WorkEvent]:
        self.read_in.append((message.subtype, message.task_id, turn_in_flight))
        if isinstance(message, TaskUpdatedMessage):
            return []
        if isinstance(message, TaskNotificationMessage):
            work = self._open.pop(message.task_id, None)
            return [] if work is None else [self._event(work, "background.finished", work.work_id)]
        above = self.open_work_of(message.data.get("parent_task_id"))
        self._parents[message.task_id] = message.data.get("parent_task_id")
        turn = turn_in_flight if above is None else above.turn
        assert turn is not None, f"the task {message.task_id} started in no turn"
        if not message.data["is_backgrounded"]:
            return []
        self._open[message.task_id] = Bound(turn, message.data["run_id"])
        return [self._event(above or Bound(turn), "background.started", message.data["run_id"])]

    def open_work_of(self, task_id: str | None) -> Bound | None:
        while task_id is not None:
            if task_id in self._open:
                return self._open[task_id]
            task_id = self._parents.get(task_id)
        return None

    def _event(self, binding: Bound, name: str, work_id: str | Absent) -> WorkEvent:
        return WorkEvent(binding, EngineEvent(name=name, data={"work_id": work_id}))


class ConversationLog:
    def __init__(self) -> None:
        self.told: list[str] = []

    def begin(self, conversation_id: str) -> None:
        self.told.append(f"begin {conversation_id}")

    def reset(self) -> None:
        self.told.append("reset")


@dataclass
class TurnEngine:
    """A drive on a connected process, and what a test does and reads of it."""

    workspace: Path
    turn_timeout_seconds: float = 3600
    transcript: Sequence[Mapping[str, Any]] = ()
    claude: ScriptedClaude = field(default_factory=ScriptedClaude)
    work: ScriptedWork = field(default_factory=ScriptedWork)
    conversation: ConversationLog = field(default_factory=ConversationLog)
    refusal = FrameError(code="engine_turn_refused", message="turn 1 ran since the event")
    interrupts_answered: int = 0
    quieter: int = 0

    def __post_init__(self) -> None:
        self.reaches: list[Sequence[ReachTool]] = []
        self.delivery = RecordedDelivery(self.workspace)
        self.ledger = TurnsLedger(self.workspace)
        self.tasks: list[asyncio.Task[None]] = []
        #: What a turn's connect does in the test's place of the subprocess's own.
        self.connect: Callable[[], Coroutine[Any, Any, bool]] = self._is_connected
        self.drive = TurnDrive(
            delivery=self.delivery,
            ledger=self.ledger,
            work=self.work,
            conversation=self.conversation,
            connect_for_turn=self._connect_for_turn,
            on_interrupted=self._count_interrupt,
            on_quieter=self._count_quieter,
            turn_timeout_seconds=self.turn_timeout_seconds,
            workspace=self.workspace,
        )
        self._marks = 0

    async def _is_connected(self) -> bool:
        return True

    async def _connect_for_turn(self, reach: Sequence[ReachTool]) -> bool:
        self.reaches.append(reach)
        return await self.connect()

    def _count_interrupt(self) -> None:
        self.interrupts_answered += 1

    def _count_quieter(self) -> None:
        self.quieter += 1

    @asynccontextmanager
    async def running(self) -> AsyncIterator[TurnEngine]:
        """The engine with its messages read, until the test is done; what a task of it raised is raised."""
        client = self.claude.client(ClaudeAgentOptions())
        await client.connect()
        self.drive.use_subprocess(client, self.transcript)
        self.start(self.drive.read_messages())
        try:
            yield self
            self._raise_failures()
        finally:
            for task in self.tasks:
                task.cancel()
            await client.disconnect()

    # --- What the holder sends --------------------------------------------------------------

    def start(self, act: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(act)
        self.tasks.append(task)
        return task

    def turn(self, number: int, text: str | None = "hello", *attachments: Attachment) -> asyncio.Task[None]:
        return self.start(self.drive.run_turn(turn_frame(number, text, *attachments)))

    async def sent_turn(self, number: int, text: str = "hello") -> str:
        """Run a platform turn to the send of its message, and return that message's uuid."""
        self.turn(number, text)
        return (await self.claude.next(Queried)).message["uuid"]

    def interrupt(self, number: int) -> asyncio.Task[None]:
        return self.start(self.drive.interrupt(InterruptFrame(id=str(uuid4()), turn=number)))

    def open_engine_turn(self, number: int) -> asyncio.Task[None]:
        """Give the turn asked for last its number."""
        return self.start(self.drive.run_engine_turn(TurnOpenedFrame(seq=self.asked()[-1].seq, turn=number)))

    def refuse_engine_turn(self) -> asyncio.Task[None]:
        return self.start(self.drive.run_engine_turn(TurnOpenedFrame(seq=self.asked()[-1].seq, error=self.refusal)))

    # --- What Claude Code writes ------------------------------------------------------------

    async def read(self, *frames: Frame) -> None:
        """Play frames, and wait until the drive has read every one."""
        self._marks += 1
        mark = f"mark {self._marks}"
        self.claude.play(*frames, state_changed(mark))
        await self.until(lambda: self.drive.state == mark)

    async def until(self, holds: Callable[[], bool]) -> None:
        async with asyncio.timeout(PATIENCE_SECONDS):
            while not holds():
                self._raise_failures()
                await asyncio.sleep(0.001)

    def _raise_failures(self) -> None:
        for task in self.tasks:
            if task.done() and not task.cancelled():
                task.result()

    # --- What was sent ----------------------------------------------------------------------

    def asked(self) -> list[EngineTurnFrame]:
        return [frame for frame in self.delivery.sent if isinstance(frame, EngineTurnFrame)]

    def is_done(self, number: int) -> bool:
        return any(isinstance(frame, TurnDoneFrame) and frame.turn == number for frame in self.delivery.sent)

    def log(self) -> list[str]:
        """Each frame sent, in order, as one line."""
        return [_line(frame) for frame in self.delivery.sent]


def turn_frame(number: int, text: str | None = "hello", *attachments: Attachment) -> TurnFrame:
    turn_input = TurnInput(text=text, attachments=list(attachments))
    return TurnFrame(id=str(uuid4()), turn=number, input_id="input", input=turn_input, reach=[])


def cost_states(*totals: object) -> Iterable[Mapping[str, Any]]:
    return [{"type": "cost-state", "totalCostUSD": total} for total in totals]


def _line(frame: NumberedFrame) -> str:
    match frame:
        case EventFrame():
            whose = f"{frame.turn}" if frame.work_id is ABSENT else f"{frame.turn}/{frame.work_id}"
            data = frame.event.data
            said = next((data[key] for key in ("text", "message", "call_id", "work_id") if key in data), "")
            return f"{whose} {frame.event.name} {said}"
        case FiguresFrame():
            return f"{frame.turn} figures {frame.input_tokens} {frame.output_tokens} {frame.cost_usd}"
        case TurnDoneFrame():
            return f"{frame.turn} done" + ("" if frame.origin_kind is ABSENT else f" {frame.origin_kind}")
        case EngineTurnFrame():
            return f"engine_turn {frame.kind}"
        case _:
            raise AssertionError(f"the drive sends no {frame.type}")
