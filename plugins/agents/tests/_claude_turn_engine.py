"""One engine life around a ``TurnDrive``: a scripted Claude Code process, the frames sent, and doubles of its seams."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from claude_agent_sdk import (
    ClaudeAgentOptions,
    Message,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
)

from tai42_agents.claude_code.engine.background_work import WORK_FINISHED
from tai42_agents.claude_code.engine.delivery import Delivery, NumberedFrame
from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    Absent,
    Attachment,
    EngineEvent,
    EngineTurnFrame,
    EventFrame,
    FiguresFrame,
    ReachTool,
    TurnDoneFrame,
    TurnFrame,
    TurnInput,
    TurnOpenedFrame,
)
from tai42_agents.claude_code.engine.task_lineage import TaskLineage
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
    """The open works, by the task messages read: each backgrounded run is one until its notification."""

    def __init__(self, lineage: TaskLineage) -> None:
        self._lineage = lineage
        self.read_in: list[tuple[str, str, int | None]] = []
        self.refused: list[str] = []
        self.refusal_failure: Exception | None = None
        #: Where set, each message's reading waits for it.
        self.may_read: asyncio.Event | None = None
        # By run: the open works, and the run whose call started each; by task, its current run.
        self._open: dict[str, Bound] = {}
        self._refused_works: set[str] = set()
        self._callers: dict[str, str | None] = {}
        self._current: dict[str, str] = {}

    async def read(
        self, message: TaskStartedMessage | TaskUpdatedMessage | TaskNotificationMessage, turn_in_flight: int | None
    ) -> list[WorkEvent]:
        self.read_in.append((message.subtype, message.task_id, turn_in_flight))
        if self.may_read is not None:
            await self.may_read.wait()
        if isinstance(message, TaskUpdatedMessage):
            return []
        if isinstance(message, TaskNotificationMessage):
            work = self._open.pop(message.data["run_id"], None)
            return [] if work is None else [self._event(work, WORK_FINISHED, work.work_id)]
        run_id = message.data["run_id"]
        self._callers[run_id] = self._current_run_of(self._lineage.task_of(message))
        above = self._open_from(self._callers[run_id])
        self._current[message.task_id] = run_id
        turn = turn_in_flight if above is None else above.turn
        assert turn is not None, f"the task {message.task_id} started in no turn"
        if not message.data["is_backgrounded"]:
            return []
        self._open[run_id] = Bound(turn, run_id)
        return [self._event(above or Bound(turn), "background.started", run_id)]

    async def refuse(self, message: TaskStartedMessage | TaskUpdatedMessage | TaskNotificationMessage) -> None:
        if self.refusal_failure is not None:
            raise self.refusal_failure
        if isinstance(message, TaskStartedMessage):
            self.refused.append(message.task_id)
            if message.data["is_backgrounded"]:
                self._refused_works.add(message.task_id)
        elif isinstance(message, TaskNotificationMessage):
            self._refused_works.discard(message.task_id)

    def take_refused_works(self) -> set[str]:
        works, self._refused_works = self._refused_works, set()
        return works

    def open_work_of(self, task_id: str | None) -> Bound | None:
        return None if self._lineage.is_refused(task_id) else self._open_from(self._current_run_of(task_id))

    def _current_run_of(self, task_id: str | None) -> str | None:
        return None if task_id is None else self._current.get(task_id)

    def _open_from(self, run_id: str | None) -> Bound | None:
        while run_id is not None:
            if run_id in self._open:
                return self._open[run_id]
            run_id = self._callers.get(run_id)
        return None

    def _event(self, binding: Bound, name: str, work_id: str | Absent) -> WorkEvent:
        return WorkEvent(binding, EngineEvent(name=name, data={"work_id": work_id}))


@dataclass
class TurnEngine:
    """A drive on a connected process, and what a test does and reads of it."""

    workspace: Path
    turn_timeout_seconds: float = 3600
    transcript: Sequence[Mapping[str, Any]] = ()
    claude: ScriptedClaude = field(default_factory=ScriptedClaude)
    messages: list[Message] = field(default_factory=list[Message])
    on_message: Callable[[Message], None] | None = None
    with_log_tail: Callable[[str], str] = lambda text: text
    refusal = "turn 1 ran since the event"
    interrupts_answered: int = 0
    quieter: int = 0

    def __post_init__(self) -> None:
        self.reaches: list[Sequence[ReachTool]] = []
        self.delivery = RecordedDelivery(self.workspace)
        self.ledger = TurnsLedger(self.workspace)
        self.lineage = TaskLineage()
        self.work = ScriptedWork(self.lineage)
        self.tasks: list[asyncio.Task[None]] = []
        #: What a turn's connect does in the test's place of the subprocess's own.
        self.connect: Callable[[], Coroutine[Any, Any, bool]] = self._is_connected
        self.drive = TurnDrive(
            delivery=self.delivery,
            ledger=self.ledger,
            work=self.work,
            lineage=self.lineage,
            on_message=self._take_message,
            connect_for_turn=self._connect_for_turn,
            on_interrupted=self._count_interrupt,
            on_quieter=self._count_quieter,
            begin_act=self._begin_act,
            with_log_tail=self.with_log_tail,
            turn_timeout_seconds=self.turn_timeout_seconds,
            workspace=self.workspace,
        )
        self._marks = 0
        self._state_read = ""

    async def _is_connected(self) -> bool:
        return True

    async def _connect_for_turn(self, reach: Sequence[ReachTool]) -> bool:
        self.reaches.append(reach)
        return await self.connect()

    def _take_message(self, message: Message) -> None:
        if isinstance(message, SystemMessage) and message.subtype == "session_state_changed":
            self._state_read = message.data["state"]
        (self.on_message or self.messages.append)(message)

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
        self.reading = self.start(self.drive.read_messages())
        try:
            yield self
            self._raise_failures()
        finally:
            for task in self.tasks:
                task.cancel()
            await client.disconnect()

    async def release_subprocess(self) -> None:
        """Let the client go as a disconnect does: its messages are read no more first."""
        self.reading.cancel()
        await asyncio.wait({self.reading})
        self.drive.release_subprocess()

    # --- What the holder sends --------------------------------------------------------------

    def start(self, act: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(act)
        self.tasks.append(task)
        return task

    def _begin_act(self, act: Coroutine[Any, Any, None]) -> None:
        self.start(act)

    def turn(self, number: int, text: str | None = "hello", *attachments: Attachment) -> asyncio.Task[None]:
        return self.start(self.drive.run_turn(turn_frame(number, text, *attachments)))

    async def sent_turn(self, number: int, text: str = "hello") -> str:
        """Run a platform turn to the send of its message, and return that message's uuid."""
        self.turn(number, text)
        return (await self.claude.next(Queried)).message["uuid"]

    def interrupt(self, number: int) -> asyncio.Task[None]:
        return self.start(self.drive.interrupt(number))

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
        await self.until(lambda: self._state_read == mark)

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

    def errors(self) -> list[tuple[int, str]]:
        """Each ``error`` event sent, in order, as its turn and its code."""
        return [
            (frame.turn, frame.event.data["code"])
            for frame in self.delivery.sent
            if isinstance(frame, EventFrame) and frame.event.name == "error"
        ]


def turn_frame(number: int, text: str | None = "hello", *attachments: Attachment) -> TurnFrame:
    turn_input = TurnInput(text=text, attachments=list(attachments), unseen=[])
    return TurnFrame(id=str(uuid4()), turn=number, input=turn_input, reach=[])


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
