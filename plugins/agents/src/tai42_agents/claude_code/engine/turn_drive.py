"""The turn that runs: what opens it, what Claude Code writes in it, and what ends it.

At most one numbered turn is open. A platform turn is open from its ``turn`` frame, and everything Claude
Code shows until its end is that turn's: the first result that took its message in ends it. A turn Claude
Code began by itself is open from its number to its next result.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Hashable,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol
from uuid import uuid4

from claude_agent_sdk import (
    ClaudeSDKClient,
    CLIJSONDecodeError,
    ConversationResetMessage,
    Message,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    UserMessage,
)

from .background_work import WORK_FINISHED
from .connect_report import ConnectReport
from .delivery import Delivery
from .engine_turns import EngineTurns, Held, ReadItem, ReadResult, origin_kind
from .env_prefix import ENV_PREFIX
from .error_codes import ErrorCode
from .figures import ConversationCost
from .input_message import input_message
from .message_table import (
    MessageTable,
    Owner,
    TaskMessage,
    TurnMessage,
    error_event,
    error_failing_its_turn,
    owner_of,
    result_events,
)
from .protocol import (
    ABSENT,
    Absent,
    EngineEvent,
    EventFrame,
    FiguresFrame,
    ReachTool,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
)
from .task_lineage import TaskLineage
from .turn_clock import TurnClock
from .turns_ledger import TurnsLedger

_logger: Final = logging.getLogger(__name__)

_IDLE: Final = "idle"


class Binding(Protocol):
    """Whose an act is: a turn's, or the open work's of ``work_id``, ``turn`` then the one that started it."""

    @property
    def turn(self) -> int:
        """The turn's number."""
        ...

    @property
    def work_id(self) -> str | Absent:
        """The open work, absent where the act is the turn's own."""
        ...


class BoundEvent(Protocol):
    """An event of background work, and whose it is."""

    @property
    def binding(self) -> Binding:
        """The turn's or the work's the event is written on."""
        ...

    @property
    def event(self) -> EngineEvent:
        """The event."""
        ...


class BackgroundWork(Protocol):
    """The engine's tasks, and the open works among them."""

    async def read(self, message: TaskMessage, turn_in_flight: int | None) -> Sequence[BoundEvent]:
        """Take a task's message, and return its events; ``turn_in_flight`` is ``None`` between turns."""
        ...

    def open_work_of(self, run_id: str | None) -> Binding | None:
        """The nearest open work from the run up, ``None`` where there is none."""
        ...

    async def refuse(self, message: TaskMessage) -> None:
        """Take a message of a run started in a turn that was refused: what it does is no turn's and no work's."""
        ...

    def take_refused_works(self) -> Iterable[str]:
        """The refused tasks that run in the background, each given once."""
        ...


@dataclass(kw_only=True, slots=True)
class _Turn:
    number: int
    clock: TurnClock
    #: The uuid of the message whose result ends the turn; ``None`` where the next result does.
    message: str | None
    #: Whether Claude Code began it.
    is_engines: bool
    #: Whether messages of a turn in flight were read since the last result.
    in_flight: bool = False
    #: Whether its message was given to Claude Code.
    is_sent: bool = False
    is_stopped: bool = False
    sending: asyncio.Task[None] | None = None

    @property
    def is_interrupted(self) -> bool:
        """Whether the daemon stopped it once its message was given, so sends Claude Code the interrupt for it."""
        return self.is_stopped and self.is_sent


class TurnDrive:
    """The turns of one engine life, over each subprocess it connects.

    ``run_turn``, ``run_engine_turn``, ``interrupt`` and ``read_messages`` each run for as long as what they
    do lasts, so each call is a task of its own; what one raises is the engine's end, but for the error
    ``fail_turn`` ends a turn by.
    """

    def __init__(
        self,
        *,
        delivery: Delivery,
        ledger: TurnsLedger,
        work: BackgroundWork,
        lineage: TaskLineage,
        on_message: Callable[[Message], None],
        connect_for_turn: Callable[[Sequence[ReachTool]], Awaitable[bool]],
        on_interrupted: Callable[[], None],
        on_quieter: Callable[[], None],
        begin_act: Callable[[Coroutine[Any, Any, None]], None],
        with_log_tail: Callable[[str], str],
        turn_timeout_seconds: float,
        workspace: Path,
    ) -> None:
        """Have no turn and no subprocess yet.

        Args:
            delivery: Sends each frame.
            ledger: The first message of each turn.
            work: The engine's tasks.
            lineage: Which run each message is of, and which runs a refused turn started.
            on_message: Handed each message once, as it is read and before anything comes of it.
            connect_for_turn: Has a subprocess connected for a turn of that reach, ``False`` where it could
                not; cancelled where the turn is stopped first.
            on_interrupted: Called once Claude Code has answered an interrupt.
            on_quieter: Called where the state turned idle, a work finished, or a turn ended or was refused.
            begin_act: Runs an act as a task of its own; what it raises is the engine's end.
            with_log_tail: Gives an error's text with the last lines of the engine's log behind it.
            turn_timeout_seconds: How long the engine itself may run in one turn.
            workspace: Where an attachment's relative path starts.
        """
        self._delivery = delivery
        self._ledger = ledger
        self._work = work
        self._lineage = lineage
        self._on_message = on_message
        self._connect_for_turn = connect_for_turn
        self._on_interrupted = on_interrupted
        self._on_quieter = on_quieter
        self._begin_act = begin_act
        self._with_log_tail = with_log_tail
        self._turn_timeout_seconds = turn_timeout_seconds
        self._workspace = workspace

        self._engine_turns = EngineTurns(delivery, ledger)
        self._cost = ConversationCost()
        self._connect_report = ConnectReport(self.report_error)
        # Errors read while no turn was open, for the next one.
        self._held_errors: list[EngineEvent] = []
        self._messages = MessageTable()
        self._client: ClaudeSDKClient | None = None
        # What was received of the client and is not read yet, from its first reading to its release; an event
        # among the messages is set once every one before it is read.
        self._unread: asyncio.Queue[Message | asyncio.Event | None] | None = None
        # Receives the client's messages: once it is done, the client answers nothing more.
        self._receiving: asyncio.Task[None] | None = None
        self._is_idle = True

        self._turn: _Turn | None = None
        self._unacknowledged_turn: int | None = None
        # Begins the turn whose frame was taken, until that is done.
        self._unbegun: Callable[[], Awaitable[_Turn | None]] | None = None
        # Every message sent, whose echo begins no turn of the engine's.
        self._sent: set[str] = set()
        # Set while a turn runs under its number.
        self._is_numbered = asyncio.Event()
        # A message and a frame are each read whole before the next.
        self._one_at_a_time = asyncio.Lock()

    # --- What the engine is doing -----------------------------------------------------------

    @property
    def is_idle(self) -> bool:
        """Whether no turn of the subprocess's own runs, by its newest word of its state.

        True until its first word, and where no subprocess is connected.
        """
        return self._is_idle

    @property
    def runs_turn(self) -> bool:
        """Whether a numbered turn runs, from its frame to its end."""
        return self._turn is not None or self._unbegun is not None

    @property
    def holds_engine_turn(self) -> bool:
        """Whether a turn Claude Code began waits for its number."""
        return self._engine_turns.holds_any

    @property
    def open_turn(self) -> int | None:
        """The number of the turn whose ``turn_done`` is not acknowledged, where there is one: from its frame on."""
        return self._unacknowledged_turn

    async def turn_in_flight(self) -> int:
        """The number of the turn that runs once every message received is read, awaited where it has none yet."""
        await self.read_received()
        while self._turn is None or not self._is_numbered.is_set():
            await self._is_numbered.wait()
        return self._turn.number

    async def read_received(self) -> None:
        """Wait until every message received so far is read.

        The SDK hands on a request of Claude Code's at once, past the messages written before it. Where a
        disconnect or the engine's end leaves some unread, this waits until it is cancelled.
        """
        if self._unread is None:
            return
        is_read = asyncio.Event()
        self._unread.put_nowait(is_read)
        await is_read.wait()

    def acknowledge_turn_done(self, turn: int) -> None:
        """Close the turn whose ``turn_done`` the holder acknowledged."""
        if self._unacknowledged_turn == turn:
            self._unacknowledged_turn = None

    # --- The turn's time --------------------------------------------------------------------

    def wait_on_platform(self, wait: Hashable, *, turn: int) -> None:
        """Stop the clock of ``turn`` while ``wait``, a question or a call of its own, goes unanswered."""
        if self._turn is not None and self._turn.number == turn:
            self._turn.clock.stop_for(wait)

    def platform_answered(self, wait: Hashable) -> None:
        """Let the clock that ``wait`` stopped go on; a wait whose turn is over changes nothing."""
        if self._turn is not None:
            self._turn.clock.go_on_after(wait)

    # --- The subprocess ---------------------------------------------------------------------

    def use_subprocess(self, client: ClaudeSDKClient, transcript: Iterable[Mapping[str, Any]]) -> None:
        """Take the client just connected, on the conversation ``transcript`` holds."""
        self._client = client
        self._cost.resume(transcript)
        self._connect_report.expect()

    async def read_messages(self) -> None:
        """Read the connected client's messages to their end, and raise what ended them.

        A disconnect ends them too: this returns once every message before it is read, and no turn begins after.
        Cancelled before the disconnect, it reads none of those that are left.
        """
        unread = self._unread = asyncio.Queue[Message | asyncio.Event | None]()
        receiving = self._receiving = asyncio.create_task(_receive(self._connected(), unread))
        try:
            while (received := await unread.get()) is not None:
                if isinstance(received, asyncio.Event):
                    received.set()
                    continue
                async with self._one_at_a_time:
                    await self._read(received)
            await receiving
        finally:
            receiving.cancel()

    def release_subprocess(self) -> None:
        """Let the client go, to be disconnected.

        Its word of its state ends with it, so the engine reads as idle, and so does a refused turn it still runs.
        """
        self._client = None
        self._unread = None
        self._is_idle = True
        self._engine_turns.release_subprocess()

    async def end_cut_turn(self) -> None:
        """End the open turn, where there is one, with what was read of it: its subprocess was disconnected.

        One whose frame was taken and whose run has not begun it yet is open too.
        """
        async with self._one_at_a_time:
            await self._end_open_turn(None)

    async def fail_turn(self, message: str) -> bool:
        """End the turn in flight by the error its client's messages ended with, and let the client go.

        That is the open turn, as ``end_cut_turn`` has it, else the one held for its number, which ends under it.

        Returns:
            Whether there was one.
        """
        error = error_event(ErrorCode.ENGINE_RESULT_ERROR, self._with_log_tail(message))
        # An act that waits for the lock already may ask the client, so it is let go behind that act.
        async with self._one_at_a_time:
            unread = self._unread
            self.release_subprocess()
            if not (await self._end_open_turn(error) or self._engine_turns.fail(error)):
                return False
            # Every message was read: what is left are the waits for that.
            while unread is not None and not unread.empty():
                if isinstance(left := unread.get_nowait(), asyncio.Event):
                    left.set()
            return True

    async def _end_open_turn(self, because: EngineEvent | None) -> bool:
        if self._unbegun is not None:
            await self._begin(self._unbegun)
        turn = self._turn
        if turn is None:
            return False
        if because is not None:
            self._send_event(error_failing_its_turn(because), turn.number)
        if turn.sending is not None:
            turn.sending.cancel()
        self._end_turn(None)
        return True

    def report_error(self, code: ErrorCode, message: str, *, ends_turn: bool = False) -> None:
        """Write an error of the engine's on the turn that runs, or first on the next one where none does.

        ``ends_turn`` says the turn that runs ends by it, which fails that turn; the next one it never fails.
        """
        event = error_event(code, message)
        if self._turn is None:
            self._held_errors.append(event)
        else:
            self._send_event(error_failing_its_turn(event) if ends_turn else event, self._turn.number)

    # --- The frames that open and stop a turn -----------------------------------------------

    def run_turn(self, frame: TurnFrame) -> Coroutine[Any, Any, None]:
        """Run the platform turn of ``frame`` to its end, and take into it what Claude Code began before it.

        The turn is ``open_turn`` from the call itself, before any of it runs.
        """
        message = str(uuid4())

        async def begin() -> _Turn:
            self._delivery.drop_engine_turn()
            turn = self._open(frame.turn, message=message)
            await self._write_held(self._engine_turns.take_all(frame.turn))
            return turn

        self._unacknowledged_turn = frame.turn
        self._unbegun = begin
        return self._run_turn(frame, message, begin)

    async def _run_turn(self, frame: TurnFrame, message: str, begin: Callable[[], Awaitable[_Turn]]) -> None:
        async with self._one_at_a_time:
            if self._unbegun is not begin:
                # It was begun and ended with the client that failed.
                return
            turn = await self._begin(begin)
        turn.sending = asyncio.create_task(self._send_message(turn, frame, message))
        timing = asyncio.create_task(self._stop_at_timeout(turn))
        tasks = {turn.sending, timing}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                # A stop cancels the sending.
                if not task.cancelled():
                    task.result()
        finally:
            for task in tasks:
                task.cancel()

    def run_engine_turn(self, frame: TurnOpenedFrame) -> Coroutine[Any, Any, None]:
        """Run the turn Claude Code began under the number ``frame`` gives it, or drop it where it is refused.

        ``frame`` is the answer to an ``engine_turn`` still kept. A turn it numbers is ``open_turn`` from the
        call itself, before any of it runs.
        """
        if frame.turn is ABSENT:
            return self._refuse_engine_turn(frame)
        seq, number = frame.seq, frame.turn

        async def begin() -> _Turn | None:
            held = self._engine_turns.open(seq, number)
            if held is None:
                return None
            turn = self._open(number, message=None)
            await self._write_held(held.messages)
            return turn

        self._unacknowledged_turn = number
        self._unbegun = begin
        return self._run_engine_turn(begin)

    async def _run_engine_turn(self, begin: Callable[[], Awaitable[_Turn | None]]) -> None:
        async with self._one_at_a_time:
            if self._unbegun is not begin:
                # It was begun and ended with the client that failed.
                return
            turn = await self._begin(begin)
            if turn is None:
                return
            self._engine_turns.ask_next()
        await self._stop_at_timeout(turn)

    async def _begin[Begun: _Turn | None](self, begin: Callable[[], Awaitable[Begun]]) -> Begun:
        self._unbegun = None
        return await begin()

    async def interrupt(self, number: int) -> None:
        """Stop the turn of ``number``, where it runs and was not stopped yet."""
        async with self._one_at_a_time:
            turn = self._turn
        if turn is not None and turn.number == number:
            await self._stop(turn)

    async def _refuse_engine_turn(self, frame: TurnOpenedFrame) -> None:
        async with self._one_at_a_time:
            held = self._engine_turns.asked_by(frame.seq)
            if held is None:
                return
            _logger.warning("the session refused a turn the engine began: %s", frame.error)
            self._engine_turns.refuse_first()
            for message in held.messages:
                await self._refuse_held(message)
            self._stop_refused_works()
            self._engine_turns.ask_next()
            self._on_quieter()
        if not held.has_ended and await self._interrupt({}) is not None:
            self._on_interrupted()

    def _open(self, number: int, *, message: str | None) -> _Turn:
        if self._turn is not None:
            raise RuntimeError(f"turn {number} came while turn {self._turn.number} runs")
        turn = _Turn(
            number=number,
            clock=TurnClock(self._turn_timeout_seconds),
            message=message,
            is_engines=message is None,
            is_sent=message is None,
        )
        self._turn = turn
        errors, self._held_errors = self._held_errors, []
        for error in errors:
            self._send_event(error, number)
        return turn

    async def _write_held(self, messages: Iterable[Held]) -> None:
        for message in messages:
            await self._write(message.item, message.run_id)
        self._announce_number()

    async def _drop(self, message: ReadItem) -> None:
        self._engine_turns.drop(message)
        await self._refuse(message)

    async def _refuse_held(self, held: Held) -> None:
        item = held.item
        if (
            not isinstance(item, ReadResult | EngineEvent | TaskStartedMessage)
            and owner_of(item) is not Owner.TURN
            and not self._lineage.is_refused(held.run_id)
        ):
            # An agent's or a task's held beside the refused turn, of no run it started: it is no part of that turn.
            await self._write(item, held.run_id)
        else:
            await self._refuse(item)

    async def _refuse(self, message: ReadItem) -> None:
        if isinstance(message, TaskStartedMessage):
            self._lineage.refuse(message)
        if isinstance(message, TaskMessage) and self._lineage.is_refused(message.data.get("run_id")):
            await self._work.refuse(message)

    def _stop_refused_works(self) -> None:
        """Have Claude Code stop what a refused turn left running in the background."""
        for task_id in self._work.take_refused_works():
            self._begin_act(self._stop_task(task_id))

    async def _stop_task(self, task_id: str) -> None:
        # Where the client is let go, the task ended with its subprocess.
        if (client := self._client) is not None:
            await self._ask(client.stop_task(task_id))

    def _announce_number(self) -> None:
        # What the refused turn asks before it ends is not the open turn's.
        if self._turn is not None and not self._engine_turns.refused_runs:
            self._is_numbered.set()

    async def _send_message(self, turn: _Turn, frame: TurnFrame, uuid: str) -> None:
        message = await asyncio.to_thread(input_message, frame.input, uuid=uuid, workspace=self._workspace)
        if not await self._connect_for_turn(frame.reach):
            async with self._one_at_a_time:
                self._end_turn(None)
            return
        turn.is_sent = True
        self._sent.add(uuid)
        self._ledger.record_sent_turn(turn.number, uuid)
        await self._connected().query(_one(message))

    # --- The stop ---------------------------------------------------------------------------

    async def _stop_at_timeout(self, turn: _Turn) -> None:
        if await turn.clock.runs_out():
            seconds = self._turn_timeout_seconds
            text = (
                f"the turn ran longer than {ENV_PREFIX}TURN_TIMEOUT_SECONDS "
                f"({int(seconds) if seconds == int(seconds) else seconds}); it was stopped"
            )
            await self._stop(turn, because=error_event(ErrorCode.TURN_TIMEOUT, text))

    async def _stop(self, turn: _Turn, *, because: EngineEvent | None = None) -> None:
        async with self._one_at_a_time:
            if self._turn is not turn or turn.is_stopped:
                return
            turn.is_stopped = True
            if because is not None:
                self._send_event(error_failing_its_turn(because), turn.number)
            if not turn.is_sent:
                if turn.sending is not None:
                    turn.sending.cancel()
                self._end_turn(None)
                return
        answer = await self._interrupt({"cancel_queued": True})
        if answer is None:
            return
        async with self._one_at_a_time:
            self._on_interrupted()
            if self._turn is turn and turn.message in answer.get("cancelled", []):
                self._end_unread(turn)

    async def _interrupt(self, members: Mapping[str, Any]) -> dict[str, Any] | None:
        """Claude Code's answer to an interrupt, ``None`` where its messages were over before it gave one."""
        # The SDK's own ``interrupt`` does not return the answer, which names the messages this cancelled.
        query: Any = self._connected()._query
        return await self._ask(query._send_control_request({"subtype": "interrupt", **members}))

    async def _ask[Answer](self, request: Coroutine[Any, Any, Answer]) -> Answer | None:
        """Claude Code's answer to a request, ``None`` where its messages were over before it gave one.

        Of itself the SDK ends such a request only where it waits as the messages end by an error; one that meets
        their plain end, or is sent after either, it leaves to its timeout.
        """
        receiving = self._receiving
        if receiving is None or receiving.done():
            request.close()
            return None
        asking = asyncio.create_task(request)
        try:
            await asyncio.wait({asking, receiving}, return_when=asyncio.FIRST_COMPLETED)
            if not asking.done():
                return None
            return asking.result()
        except CLIJSONDecodeError:
            # What ended the messages is raised by their reading too, which ends the turn or the engine by it.
            return None
        finally:
            asking.cancel()

    def _end_unread(self, turn: _Turn) -> None:
        """End a turn whose message Claude Code will never read: at once, or with the turn that runs in its window."""
        if turn.in_flight:
            turn.message = None
        else:
            self._end_turn(None)

    # --- What Claude Code writes ------------------------------------------------------------

    async def _read(self, message: Message) -> None:
        self._on_message(message)
        self._lineage.read_calls(message)
        owner = owner_of(message)
        if owner is Owner.ENGINE:
            self._read_of_engine(message)
        elif owner is Owner.TURN:
            await self._read_of_turn(message, None)
        else:
            await self._read_of_task(message)
        self._stop_refused_works()

    def _read_of_engine(self, message: Message) -> None:
        if isinstance(message, ConversationResetMessage):
            self._cost.reset()
        elif isinstance(message, SystemMessage):
            if message.subtype == "init":
                self._connect_report.read(message.data)
            elif message.subtype == "session_state_changed":
                self._is_idle = message.data["state"] == _IDLE
                if self._is_idle:
                    self._on_quieter()

    async def _read_of_turn(self, message: Message, run_id: str | None) -> None:
        item = ReadResult(message, self._cost.figures_of(message)) if isinstance(message, ResultMessage) else message
        if self._engine_turns.refused_runs:
            await self._drop(item)
            self._announce_number()
            # The refused turn may have taken in the open one's message: its result is then that one's too.
            if not self._ends_turn(item):
                return
        if self._turn is not None:
            await self._write(item, run_id)
        elif not (isinstance(item, UserMessage) and item.uuid in self._sent):
            self._engine_turns.hold(Held(item, run_id))

    async def _read_of_task(self, message: Message) -> None:
        is_start = isinstance(message, TaskStartedMessage)
        if is_start:
            self._lineage.read_start(message)
        run_id = self._lineage.run_of(message)
        if self._engine_turns.holds_run(run_id):
            self._engine_turns.hold_beside(Held(message, run_id))
        elif self._work.open_work_of(run_id) is not None:
            await self._write(message, run_id)
        elif is_start and run_id is None:
            await self._read_of_turn(message, None)
        elif self._lineage.is_refused(run_id):
            await self._refuse(message)
        elif self._engine_turns.holds_any:
            # It is of no run known here, or of one that is over: it keeps its place.
            self._engine_turns.hold_beside(Held(message, run_id))
        elif is_start:
            await self._read_of_turn(message, run_id)
        else:
            await self._write(message, run_id)

    # --- What the holder is sent ------------------------------------------------------------

    async def _write(self, item: ReadItem, run_id: str | None) -> None:
        """Write a message's events on the open work its run is of, else on the turn that runs."""
        if isinstance(item, ReadResult):
            await self._write_result(item)
            return
        if isinstance(item, EngineEvent):
            self._write_failure(item)
            return
        work = self._work.open_work_of(run_id)
        if (
            self._turn is not None
            and work is None
            and not isinstance(item, TaskUpdatedMessage | TaskNotificationMessage)
        ):
            self._turn.in_flight = True
        if isinstance(item, TaskMessage):
            await self._write_task(item)
        elif isinstance(item, TurnMessage):
            for event in self._messages.events(item):
                if work is not None:
                    self._send_event(event, work.turn, work.work_id)
                elif self._turn is not None:
                    self._send_event(event, self._turn.number)
                else:
                    _logger.warning("an agent of no open work wrote between turns: %s", event)

    async def _write_task(self, message: TaskMessage) -> None:
        for bound in await self._work.read(message, self._turn.number if self._turn is not None else None):
            self._send_event(bound.event, bound.binding.turn, bound.binding.work_id)
            if bound.event.name == WORK_FINISHED:
                self._on_quieter()

    async def _write_result(self, read: ReadResult) -> None:
        turn = self._running()
        is_end = self._ends_turn(read)
        events = result_events(
            read.message, is_interrupted=turn.is_interrupted, ends_turn=is_end, with_log_tail=self._with_log_tail
        )
        for event in events:
            self._send_event(event, turn.number)
        try:
            if is_end and (client := self._client) is not None:
                await self._connect_report.ask_again(lambda: self._ask(client.get_mcp_status()))
        finally:
            # A disconnect cuts the question, never what the result gave.
            self._count_result(turn, read)
            if is_end:
                self._end_turn(origin_kind(read.message.origin))

    def _write_failure(self, error: EngineEvent) -> None:
        """Write the error a held turn ended with, which ends it, or leaves the platform turn that took it running."""
        turn = self._running()
        self._send_event(error_failing_its_turn(error) if turn.is_engines else error, turn.number)
        turn.in_flight = False
        if turn.is_engines:
            self._end_turn(None)

    def _count_result(self, turn: _Turn, read: ReadResult) -> None:
        turn.in_flight = False
        self._delivery.send(
            lambda seq: FiguresFrame(
                seq=seq,
                turn=turn.number,
                input_tokens=read.figures.input_tokens,
                output_tokens=read.figures.output_tokens,
                cost_usd=read.figures.cost_usd,
            )
        )

    def _ends_turn(self, item: ReadItem) -> bool:
        if self._turn is None or not isinstance(item, ReadResult):
            return False
        result, message = item.message, self._turn.message
        return message is None or message in {result.user_message_uuid, *(result.user_message_uuids or [])}

    def _end_turn(self, origin: str | None) -> None:
        turn = self._running()
        turn.clock.close()
        self._turn = None
        self._is_numbered.clear()
        self._delivery.send(
            lambda seq: TurnDoneFrame(seq=seq, turn=turn.number, origin_kind=origin if turn.is_engines else ABSENT)
        )
        self._on_quieter()

    def _send_event(self, event: EngineEvent, turn: int, work_id: str | Absent = ABSENT) -> None:
        self._delivery.send(lambda seq: EventFrame(seq=seq, turn=turn, work_id=work_id, event=event))

    def _running(self) -> _Turn:
        if self._turn is None:
            raise RuntimeError("no turn runs")
        return self._turn

    def _connected(self) -> ClaudeSDKClient:
        if self._client is None:
            raise RuntimeError("no Claude Code subprocess is connected")
        return self._client


async def _receive(client: ClaudeSDKClient, unread: asyncio.Queue[Message | asyncio.Event | None]) -> None:
    # The SDK stops reading the subprocess at a hundred unread messages, the answer to a request behind them too.
    try:
        async for message in client.receive_messages():
            unread.put_nowait(message)
    finally:
        unread.put_nowait(None)


async def _one(message: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    yield message
