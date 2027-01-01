"""The scripted engine every fake kind runs: no model, each act of the engine set by its template's ``kind_settings``.

``build`` writes the template's agent file at the workspace's root and its skills' files under the kind's
``skills_path``; a turn answers its input's text back as one
message, or as the several numbered ones the script asks for, the turn's own count where the script numbers each
turn's, or as none — the thread lines it was handed, each with its files, shown after the text where the script says,
and each message streamed word by word as deltas before it where the script says —, then its usage; where the
script says, an input naming a workspace file after :data:`READ_FILE_PREFIX` is answered with that file's text.
The script (:class:`ScriptSettings`) makes a turn hold
until it is stopped, call a tool through the bridge — its own session's id among the arguments where the script names
the argument —, read the reach, report its credentials — each under its name, with a connection's way —, start a work
the session's next turn finishes first — its result past the runtime's bound written whole to a workspace file —,
await a tool of its own to its end, record each start, placement, fork and shutdown of its engine, report the
template version it runs, or emit an event the platform refuses; it makes a step raise or fail on the kind's own
terms — at every call of that step, or at the calls it numbers, its ``rt.fail`` called from a task of the engine's
own where the script says —, a shutdown report its failure or raise it, an interrupt take its time, and the first
``attach``, ``start``, ``fork`` or ``turn`` it names hold until the test releases it through a host directory
(``host_signals``) — a ``start`` failed before its hold where the script says —, and a held turn ended with its hold
call ``fail`` and ``open_turn``, writing what each raised to that directory; and it makes the engine open a turn of
its own once it is up — at its start, once an input's turn ended and the session reads ``idle``, or while the holder
waits on its rewind, its shutdown or a fork of the session,
held there until the test releases it, the event itself held before its ``open_turn`` until the test lets it there
and presented twice where the script says, the engine failing the session in that window where the script says —, and
act through that turn after its end, writing what each act raised to the workspace. It names the image its
environment is prepared from and the state its engine reports at a take-over, and it can end its own worker at a
point it names — after the first frame of an event, or the one it numbers —: the engine keeps its state in the
workspace and presents to the next holder what the log has not acknowledged. A turn can ask its person a question
through ``rt.ask`` before it answers, its reply then the ask's end as the kind was handed it, and the engine can lose
its worker as an ask's end is handed to it, before it reads it. A turn can call a tool through the bridge while its
own ask waits, the ask kept in the workspace so the next holder's kind takes the turn up after a lost worker,
presenting the call again and waiting on the same ask. A turn's tool can be called through the bridge several times
side by side, its reply then each call's result in order, or a turn can call the tool its input names
(:class:`ScriptedCall` as its text) with the arguments it names; and the work a turn started — one work or several
— can, once that turn ended, ask through the work and call a tool through the work's bridge, writing what each raised or
returned to the workspace, and the next turn finishes every open work first or the oldest of them the script numbers,
each work emitting a final message of its own before its end where the script says; the engine's own turn can ask its
question before its message, and the engine names its event's kind at the turn's open, at its end, at both or at
neither. The engine can end under its holder where the script says (:data:`EngineGonePoint`): the kind reports it
through ``rt.engine_gone`` from inside a kind call, from a task of its own after one, or between turns, and a turn the
end cut stops as the holder ends it, its ``usage`` reported with no frame and no figure. Every event the script does
not malform carries the engine's own frame id, unique per session across workers. A held turn the script leaves
unanswered ends, once stopped, with its usage alone, no reply. A task of the engine's own that raises fails the
session through ``rt.fail`` with what it raised (:data:`ENGINE_TASK_FAILED_CODE`)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Annotated, Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.agent_kinds import (
    Acknowledged,
    Asker,
    AskOutcome,
    BackgroundFinishedEvent,
    BackgroundStartedEvent,
    BridgeCallResult,
    ConnectionsSetting,
    EngineOrigin,
    EngineState,
    EngineToolCall,
    EngineToolResult,
    FinalMessage,
    HoldEnded,
    KindCapabilities,
    KindEvent,
    MessageDeltaEvent,
    MessageFinalEvent,
    MessageText,
    ReasoningDeltaEvent,
    ResolvedAttachment,
    ResolvedInput,
    RewindResult,
    RuntimeRefused,
    SessionRuntime,
    ShutdownResult,
    ToolCallEvent,
    ToolResultEvent,
    TurnRuntime,
    TurnUsage,
    UnseenLine,
    UsageEvent,
    WorkFinished,
    WorkStarted,
)
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.interactions import AnswerFormat
from tai42_contract.sandbox.base import SessionSandbox
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions import AgentTemplate, SessionRecord

from tai42_e2e_kinds.engine_state import (
    AskBesideCall,
    EngineAct,
    EngineEvent,
    EngineFrame,
    LossPoint,
    SessionEngineState,
    count_step_call,
    engine_is_up,
    lose_worker,
    mark_engine_up,
    read_engine_state,
    record_attach,
    record_engine_act,
    unacknowledged,
    write_engine_state,
)
from tai42_e2e_kinds.host_signals import (
    hold_call,
    mark_asked,
    mark_holding,
    released,
    wait_for_open,
    wait_for_release,
    write_after_hold,
    write_opened,
)

logger = logging.getLogger(__name__)

#: The file the agent file is written to, at the workspace's root.
AGENT_FILE = "AGENTS.md"

#: What a turn's input starts with to ask for a workspace file's text, where the script reads named files.
READ_FILE_PREFIX = "read "

#: The image the scripted engine runs in; it runs nothing of its own.
SCRIPTED_IMAGE = "python:3.13-slim"


#: How long the engine waits, after its ``open_turn`` call, before it ends its worker with the call's
#: command written and not taken (the holder is busy in the kind's call the engine raised its event in).
ORPHAN_WINDOW_SECONDS = 1.0

#: The engine's own tool a turn awaits to its end where the script says, reported as its ``tool.call``/``tool.result``.
ENGINE_TOOL = "engine_lookup"

#: The workspace file holding what each act through an engine turn after its end raised (``null`` where none).
ENDED_TURN_ACTS_FILE = ".ended-turn-acts.json"

#: The workspace directory holding, per work, what its ask raised (``null`` where none) and what its bridge call
#: returned (:func:`work_acts_path`).
WORK_ACTS_DIR = ".work-acts"

#: How long the work waits for the turn that started it to end before it acts.
_TURN_END_SECONDS = 60.0

#: The workspace directory a work's whole result goes to where it passes the runtime's bound.
WORK_RESULTS_DIR = ".work-results"

#: The name of the event the engine emits outside the vocabulary.
UNLISTED_EVENT = "engine.thought"

#: The words a worded work's ``message.final`` carries, and the tokens of its ``usage``.
WORK_WORDS = "the work's own words"
WORK_TOKENS = 7

#: Where a turn's worded work speaks: before anything else of the turn — under ``hold`` before the hold, with an ``ask``
#: before the ask, the work left open —, or after the turn's own ``usage``, the work finished there.
WordedWork = Literal["before", "after"]

#: What a malformed turn emits in place of its message: an event outside the vocabulary, or a message carrying no
#: frame id.
Malformed = Literal["unlisted", "frameless"]

#: How long the kind waits for the holder to execute the ``fail`` it wrote before it ends its worker there.
_FAILED_WRITE_SECONDS = 60.0

#: The steps the script can make fail: raised, or failed through ``rt.fail`` with ``fail_code``; ``between_turns`` is
#: the kind's own act from a task of its own once a turn ended and the session reads ``idle``.
FailingStep = Literal["build", "start", "place", "fork", "rewind", "shutdown", "between_turns"]

#: Where the kind reports its engine's end through ``rt.engine_gone``: inside ``start``, ``place_credentials``,
#: ``attach``, ``interrupt``, ``rewind`` (which then raises ``fail_text``) or ``shutdown``; from a task of its own
#: right after ``place_credentials`` or ``shutdown`` returned (``after_place``, ``after_shutdown``); inside ``turn``'s
#: iteration once its works started and its ask was raised (``turn``), or inside the engine's own turn the same way
#: through the turn's runtime (``engine_turn``); from a task of its own once a turn ended and the session reads
#: ``idle`` (``between_turns``), or once a step the script fails left the session ``failed`` (``once_failed``).
EngineGonePoint = Literal[
    "start",
    "place",
    "after_place",
    "turn",
    "engine_turn",
    "interrupt",
    "between_turns",
    "attach",
    "rewind",
    "shutdown",
    "after_shutdown",
    "once_failed",
]

#: Where the engine names its event's kind: at the turn's ``open_turn``, at its ``end``, at both, or at neither.
EngineEventNamed = Literal["open", "end", "both", "never"]

#: The name the arrivals at the script's ``engine_gone_at`` are counted under in the workspace.
_ENGINE_GONE_ARRIVALS = "engine_gone"

#: What the kind reports as its engine's end, where the script names no text.
ENGINE_GONE_TEXT = "the engine's process exited"

#: The code of the session's failure a task of the engine's own that raised writes, its message what the task raised.
ENGINE_TASK_FAILED_CODE = "engine_task_failed"

#: The kind calls the script can hold until the test releases them.
HeldCall = Literal["attach", "start", "fork", "turn"]

#: The kind calls the engine's own event can be raised in, the call held while the event asks for its turn.
EventCall = Literal["rewind", "shutdown", "fork"]


class ScriptedAsk(BaseModel):
    """The question a turn asks its person through ``rt.ask`` before it answers, and what ends it unanswered."""

    model_config = ConfigDict(extra="forbid")

    question: str
    answer_format: AnswerFormat = AnswerFormat.TEXT
    schema_: dict[str, Any] | None = Field(default=None, alias="schema")
    on_expiry: Literal["kill", "resume"] = "resume"
    expiry_seconds: float | None = None


class ScriptedCall(BaseModel):
    """A tool a turn calls through the bridge, and its arguments."""

    model_config = ConfigDict(extra="forbid")

    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ScriptSettings(BaseModel):
    """The script a template gives the engine, every member off by default."""

    model_config = ConfigDict(extra="forbid")

    reply_prefix: str = "echo: "
    show_unseen: bool = False
    replies: int = Field(default=1, ge=0)
    replies_by_turn: list[Annotated[int, Field(ge=0)]] = Field(default_factory=list)
    answer_named_file: bool = False
    deltas: bool = False
    reasoning: bool = False
    hold: bool = False
    call_tool: str | None = None
    call_arguments: dict[str, Any] = Field(default_factory=dict)
    own_session_argument: str | None = None
    call_arguments_each: list[dict[str, Any]] | None = None
    input_calls: bool = False
    list_reach: bool = False
    search_reach: str | None = None
    describe_tool: str | None = None
    report_credentials: bool = False
    report_template: bool = False
    background: bool = False
    background_works: int = 1
    finish_works: int | None = None
    background_result_bytes: int | None = None
    work_final: bool = False
    engine_tool: bool = False
    record_engine_acts: bool = False
    fail_at: FailingStep | None = None
    fail_calls: list[int] | None = None
    fail_text: str = "scripted failure"
    fail_code: str | None = None
    fail_from_task: bool = False
    fail_before_hold: bool = False
    shutdown_raises: bool = False
    interrupt_seconds: float = 0.0
    engine_event: str | None = None
    engine_event_at: Literal["start", "between_turns", "rewind", "shutdown", "fork"] = "start"
    engine_event_named: EngineEventNamed = "open"
    engine_turn_then: Literal["fail"] | None = None
    signal_dir: str | None = None
    hold_before_open: bool = False
    present_twice: bool = False
    hold_call: HeldCall | None = None
    act_after_end: bool = False
    act_after_hold: bool = False
    unanswered_after_hold: bool = False
    lose_worker_at: LossPoint | None = None
    lose_worker_after: int = Field(default=1, ge=1)
    malformed: Malformed | None = None
    image: str = SCRIPTED_IMAGE
    attach_state: EngineState = "idle"
    ask: ScriptedAsk | None = None
    engine_ask: ScriptedAsk | None = None
    ask_beside: ScriptedCall | None = None
    work_ask: ScriptedAsk | None = None
    work_call_tool: str | None = None
    work_call_arguments: dict[str, Any] = Field(default_factory=dict)
    worded_work: WordedWork | None = None
    drop_turn_at_loss: bool = False
    engine_gone_at: EngineGonePoint | None = None
    engine_gone_calls: list[int] | None = None
    engine_gone_text: str = ENGINE_GONE_TEXT
    engine_gone_reports: int = Field(default=1, ge=1)
    engine_gone_end_seconds: float = 0.0


class UnlistedEvent(BaseModel):
    """An event no kind may emit: its name is outside the vocabulary."""

    event: str = UNLISTED_EVENT


class ScriptedKind:
    """One fake kind: its declaration as the plug point names it, and the scripted engine."""

    capabilities = KindCapabilities(custom_image=True)
    kind_settings_schema = ScriptSettings
    remove: Callable[[SessionRecord], Awaitable[None]] | None = None
    state_lifetime_seconds: Callable[[], int] | None = None

    def __init__(
        self,
        name: str,
        *,
        credential_settings: list[str],
        connections_setting: ConnectionsSetting | None = None,
        signin_connector: str | None = None,
        signin_fallback_setting: str | None = None,
        skills_path: str = ".skills",
    ) -> None:
        self.name = name
        self.credential_settings = credential_settings
        self.connections_setting = connections_setting
        self.signin_connector = signin_connector
        self.signin_fallback_setting = signin_fallback_setting
        self.skills_path = skills_path
        self._epoch = uuid4().hex[:8]
        self._frames: dict[str, count[int]] = {}
        self._acknowledged: dict[str, str | None] = {}
        self._interrupted: dict[str, asyncio.Event] = {}
        self._open_work: dict[str, list[str]] = {}
        self._presented_at_loss_point: dict[str, int] = {}
        self._runtimes: dict[str, SessionRuntime] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._ask_ends: dict[str, asyncio.Future[AskOutcome]] = {}
        self._engine_ended: set[str] = set()

    def engine_hosts(self) -> list[str]:
        return []

    def _frame(self, rt: SessionRuntime) -> str:
        return f"{rt.session.id}:{self._epoch}:{next(self._frames.setdefault(rt.session.id, count(1)))}"

    def environment(self, template: AgentTemplate) -> PreparedEnvironment:
        """Prepared from the script's image, or the template's own where its environment names one."""
        image = template.environment.image or ScriptSettings.model_validate(template.kind_settings).image
        return PreparedEnvironment(image=image, home_path="/root")

    @staticmethod
    def _script(rt: SessionRuntime) -> ScriptSettings:
        return ScriptSettings.model_validate(rt.template.kind_settings)

    @staticmethod
    async def _fails(rt: SessionRuntime, script: ScriptSettings, step: FailingStep) -> bool:
        """Whether this call of ``step`` fails: the script names it, at every call or at this call's number.

        The calls are counted in the session's workspace from 1, over every script naming the step, so the count
        goes on across workers."""
        if script.fail_at != step:
            return False
        number = await count_step_call(rt.sandbox, step)
        return script.fail_calls is None or number in script.fail_calls

    async def _step(self, rt: SessionRuntime, step: FailingStep) -> bool:
        """Fail ``step`` as the script says: raise, or ``rt.fail`` with its code; ``False`` where it failed."""
        script = self._script(rt)
        if not await self._fails(rt, script, step):
            return True
        if script.engine_gone_at == "once_failed":
            self._spawn(rt, self._engine_gone_once_failed(rt))
        if script.fail_code is None:
            raise RuntimeError(script.fail_text)
        failing = rt.fail(script.fail_code, script.fail_text)
        await (asyncio.ensure_future(failing) if script.fail_from_task else failing)
        await self._lose_worker_at(rt, "fail_written")
        if script.lose_worker_at == "failed":
            self._spawn(rt, self._lose_worker_once_failed(rt))
        return False

    async def _lose_worker_once_failed(self, rt: SessionRuntime) -> None:
        """End the worker as soon as the holder executed the ``fail`` the kind wrote: its held record reads ``failed``.

        Where the engine lost a worker already, nothing."""
        state = await read_engine_state(rt.sandbox)
        if state.worker_lost:
            return
        await _until_state(rt, "failed", _FAILED_WRITE_SECONDS)
        await lose_worker(rt.sandbox, state)

    async def _reports_engine_gone(self, rt: SessionRuntime, point: EngineGonePoint) -> bool:
        """Whether the kind reports its engine's end at this arrival at ``point``: the script names it, at every arrival
        or at the arrival it numbers.

        The arrivals are counted in the session's workspace from 1, so the count goes on across workers."""
        script = self._script(rt)
        if script.engine_gone_at != point:
            return False
        number = await count_step_call(rt.sandbox, _ENGINE_GONE_ARRIVALS)
        return script.engine_gone_calls is None or number in script.engine_gone_calls

    async def _engine_gone(self, rt: SessionRuntime) -> None:
        """Report the engine's end through ``rt.engine_gone``, as many times as the script says, then mark it down."""
        script = self._script(rt)
        self._engine_ended.add(rt.session.id)
        for _ in range(script.engine_gone_reports):
            await rt.engine_gone(script.engine_gone_text)
        try:
            sandbox = rt.sandbox
        except RuntimeRefused:
            # No compute is up: the engine ended with it, so it is already down.
            return
        await mark_engine_up(sandbox, False)

    async def _engine_gone_once_failed(self, rt: SessionRuntime) -> None:
        """Report the engine's end at the loop turn the held record reads ``failed``."""
        await _until_state(rt, "failed", _FAILED_WRITE_SECONDS)
        await self._engine_gone(rt)

    async def _between_turns(self, rt: SessionRuntime) -> None:
        """Once the turn ended and the session reads ``idle``: the kind's own act there, then its engine's end or its
        engine's own event, each where the script names it."""
        await _until_state(rt, "idle", _TURN_END_SECONDS)
        await self._step(rt, "between_turns")
        if await self._reports_engine_gone(rt, "between_turns"):
            await self._engine_gone(rt)
        script = self._script(rt)
        if script.engine_event is not None and script.engine_event_at == "between_turns":
            await self._engine_event(rt, EngineEvent(frame_id=self._frame(rt), kind=script.engine_event))

    async def build(self, rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        script = ScriptSettings.model_validate(template.kind_settings)
        if await self._fails(rt, script, "build"):
            raise RuntimeError(script.fail_text)
        await rt.sandbox.put_file(AGENT_FILE, template.instructions.encode())
        for skill in template.skills:
            for file_id in skill.files or []:
                data, _ = await tai42_app.storage.resource_manager.load_stored(file_id, with_mime=False)
                await rt.sandbox.put_file(
                    f"{self.skills_path}/{skill.name}/{file_id.removeprefix(f'{skill.source}/')}", data
                )
        versions = ",".join(str(document.version) for document in previous) or "none"
        await rt.sandbox.put_file(".previous-build", versions.encode())

    def _spawn(self, rt: SessionRuntime, work: Awaitable[None]) -> None:
        """Run ``work`` as a task of the engine's own; one that raises fails ``rt``'s session with what it raised.

        A failure that could not fail the session ends the task and is logged at its end with what the work raised.
        """
        task = asyncio.ensure_future(_failing_the_session(rt, work))
        self._tasks.add(task)

        def _end_spawned_task(finished: asyncio.Task[None]) -> None:
            self._tasks.discard(finished)
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                logger.error("session %s: its engine's task failure could not fail it", rt.session.id, exc_info=exc)

        task.add_done_callback(_end_spawned_task)

    async def _record(self, rt: SessionRuntime, act: EngineAct) -> None:
        if self._script(rt).record_engine_acts:
            await record_engine_act(rt.sandbox, act)

    async def _hold(self, rt: SessionRuntime, call: HeldCall) -> None:
        """Hold ``call`` until the test releases it, where the script holds that call."""
        script = self._script(rt)
        if script.hold_call != call:
            return
        if script.signal_dir is None:
            raise RuntimeError(f"the script holds the kind's {call} with no signal_dir")
        await hold_call(script.signal_dir, call)

    async def start(self, rt: SessionRuntime) -> None:
        """Start a new engine: none of the works an engine before it held is open on it."""
        script = self._script(rt)
        self._runtimes[rt.session.id] = rt
        self._engine_ended.discard(rt.session.id)
        self._open_work.pop(rt.session.id, None)
        started = await self._step(rt, "start") if script.fail_before_hold else None
        await self._hold(rt, "start")
        await self._record(rt, "start")
        if await self._reports_engine_gone(rt, "start"):
            await self._engine_gone(rt)
        if started is None:
            started = await self._step(rt, "start")
        if started and rt.session.id not in self._engine_ended:
            await mark_engine_up(rt.sandbox, True)
        if started and script.engine_event is not None and script.engine_event_at == "start":
            self._spawn(rt, self._engine_event(rt, EngineEvent(frame_id=self._frame(rt), kind=script.engine_event)))

    async def _engine_event(self, rt: SessionRuntime, event: EngineEvent) -> None:
        """Run the engine's event as a turn of its own, kept in the engine's state until its end."""
        script = self._script(rt)
        state = await read_engine_state(rt.sandbox)
        state.event = event
        await write_engine_state(rt.sandbox, state)
        if (script.hold_before_open or script.present_twice) and script.signal_dir is None:
            raise RuntimeError("the script holds or presents twice an engine event with no signal_dir")
        if script.hold_before_open and script.signal_dir is not None:
            mark_holding(script.signal_dir)
            await wait_for_open(script.signal_dir)
        calls: list[asyncio.Future[TurnRuntime]] = [
            asyncio.ensure_future(rt.open_turn(_opened_origin(script, event), event.frame_id))
        ]
        if script.present_twice:
            calls.append(asyncio.ensure_future(rt.open_turn(_opened_origin(script, event), event.frame_id)))
        if script.lose_worker_at == "engine_turn" and not state.worker_lost:
            await asyncio.sleep(ORPHAN_WINDOW_SECONDS)  # noqa: TID251 — the window under test: the holder is held in the kind's call
            await lose_worker(rt.sandbox, state)
        later: list[asyncio.Future[TurnRuntime]] = []
        if script.signal_dir is not None:
            await self._in_the_window(rt, script, script.signal_dir)
            opened, later = await _first_opened(script.signal_dir, calls)
            if opened is None:
                return
            turn = opened
        else:
            turn = await calls[0]
        if script.lose_worker_at == "turn.started" and not state.worker_lost:
            await lose_worker(rt.sandbox, state)
        if await self._reports_engine_gone(rt, "engine_turn"):
            await self._engine_turn_cut_by_engine_end(rt, script, turn)
            state.event = None
            await write_engine_state(rt.sandbox, state)
            await turn.end(_origin_kind_at_end(script, event))
            return
        if script.engine_ask is not None:
            ask_id = await self._raise_ask(rt, script.engine_ask, turn)
            await self._ask_ends.setdefault(ask_id, asyncio.get_running_loop().create_future())
        await turn.emit(MessageFinalEvent(frame_id=self._frame(rt), data=FinalMessage(text=f"engine: {event.kind}")))
        await turn.emit(
            UsageEvent(frame_id=self._frame(rt), data=TurnUsage(input_tokens=0, output_tokens=0, cost_usd=0))
        )
        state.event = None
        await write_engine_state(rt.sandbox, state)
        await turn.end(_origin_kind_at_end(script, event))
        for call in later:
            await asyncio.wait([call])
            _answered(str(script.signal_dir), call)
        if script.act_after_end:
            await self._act_after_end(rt, turn, event)

    async def _engine_turn_cut_by_engine_end(
        self, rt: SessionRuntime, script: ScriptSettings, turn: TurnRuntime
    ) -> None:
        """Start the turn's works and raise its ask through the turn's runtime, report the engine's end, and once the
        holder interrupted the turn, report its ``usage`` with no frame and no figure."""
        interrupted = self._interrupted[rt.session.id] = asyncio.Event()
        for frame in self._work_started_frames(rt, script):
            await turn.emit(_kind_event(frame))
        if script.engine_ask is not None:
            await self._raise_ask(rt, script.engine_ask, turn)
        await self._engine_gone(rt)
        await interrupted.wait()
        await turn.emit(_usage_of_an_ended_engine())

    async def _in_the_window(self, rt: SessionRuntime, script: ScriptSettings, signal_dir: str) -> None:
        """Act in the window between the event's ``open_turn`` and the holder's execution of its command, then tell
        the test the window is open."""
        await asyncio.sleep(ORPHAN_WINDOW_SECONDS)  # noqa: TID251 — the window under test: the holder is held in the kind's call
        if script.engine_turn_then == "fail":
            if script.fail_code is None:
                raise RuntimeError("the script fails the session in an engine turn's window with no fail_code")
            await rt.fail(script.fail_code, script.fail_text)
        mark_asked(signal_dir)

    async def _raise_event_in(
        self, rt: SessionRuntime, call: EventCall, raised_on: SessionRuntime | None = None
    ) -> None:
        """Raise the script's engine event inside the kind call ``call``, once — on ``raised_on``'s session, a fork's
        source, else on ``rt``'s — and hold the call while the event asks for its turn: until the test releases it,
        or until the worker is lost where the script loses it there."""
        script = self._script(rt)
        if script.engine_event is None or script.engine_event_at != call:
            return
        if script.signal_dir is not None and released(script.signal_dir):
            return
        if (await read_engine_state(rt.sandbox)).worker_lost:
            return
        on = rt if raised_on is None else raised_on
        self._spawn(on, self._engine_event(on, EngineEvent(frame_id=self._frame(on), kind=script.engine_event)))
        if script.signal_dir is not None:
            await wait_for_release(script.signal_dir)
        elif script.lose_worker_at == "engine_turn":
            await asyncio.Event().wait()

    async def _act_after_end(self, rt: SessionRuntime, turn: TurnRuntime, event: EngineEvent) -> None:
        """Emit, call a tool and open the turn again by its frame after its end; what each raised to the workspace."""
        acts: dict[str, Callable[[], Awaitable[object]]] = {
            "emit": lambda: turn.emit(MessageFinalEvent(frame_id=self._frame(rt), data=FinalMessage(text="late"))),
            "bridge.call": lambda: turn.bridge.call(self._frame(rt), ENGINE_TOOL, {}),
            "open_turn": lambda: rt.open_turn(_opened_origin(self._script(rt), event), event.frame_id),
        }
        raised = await _raised_by(acts)
        await rt.sandbox.put_file(ENDED_TURN_ACTS_FILE, json.dumps(raised).encode())

    async def _act_after_hold(self, rt: SessionRuntime, script: ScriptSettings) -> None:
        """Call ``fail``, ``open_turn`` and ``engine_gone`` once the hold the turn ran under ended; what each raised to
        the host."""
        if script.signal_dir is None:
            raise RuntimeError("the script acts after its hold with no signal_dir")
        acts: dict[str, Callable[[], Awaitable[object]]] = {
            "fail": lambda: rt.fail("engine_lost", "the engine acts after its hold"),
            "open_turn": lambda: rt.open_turn(EngineOrigin(kind="after-hold"), self._frame(rt)),
            "engine_gone": lambda: rt.engine_gone("the engine ended after its hold"),
        }
        write_after_hold(script.signal_dir, await _raised_by(acts))

    async def place_credentials(self, rt: SessionRuntime) -> None:
        reports_after = await self._reports_engine_gone(rt, "after_place")
        await self._record(rt, "place")
        if await self._reports_engine_gone(rt, "place"):
            await self._engine_gone(rt)
        await self._step(rt, "place")
        if reports_after:
            self._spawn(rt, self._engine_gone(rt))

    async def attach(self, rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        """Report the engine's state, matching what it holds to what the log acknowledged; an engine not up is gone.

        Turn frames it holds take up the log's open turn, unless the script drops the turn at the loss; an unfinished
        event is presented again — its turn taken up where the log holds it open, opened anew where it does not. The
        engine's end the script reports here is reported before the state."""
        self._runtimes[rt.session.id] = rt
        await self._hold(rt, "attach")
        await record_attach(rt.sandbox, acknowledged)
        if not await engine_is_up(rt.sandbox):
            return "gone"
        if await self._reports_engine_gone(rt, "attach"):
            await self._engine_gone(rt)
        state = await read_engine_state(rt.sandbox)
        if state.frames and acknowledged.turn is not None and not self._script(rt).drop_turn_at_loss:
            self._acknowledged[rt.session.id] = acknowledged.frame_id
            return "mid_turn"
        if state.asking is not None and acknowledged.turn is not None:
            return "mid_turn"
        if state.event is not None:
            self._spawn(rt, self._engine_event(rt, state.event))
            if acknowledged.turn is not None and acknowledged.turn.frame_id == state.event.frame_id:
                return "mid_turn"
        return self._script(rt).attach_state

    async def _answer_text(self, rt: SessionRuntime, script: ScriptSettings, text: str) -> str:
        if script.answer_named_file and text.startswith(READ_FILE_PREFIX):
            return (await rt.sandbox.get_file(text.removeprefix(READ_FILE_PREFIX))).decode()
        if script.input_calls:
            call = ScriptedCall.model_validate_json(text)
            return json.dumps(_call_result(await rt.bridge.call(self._frame(rt), call.tool, call.arguments)))
        if script.call_tool is not None and script.call_arguments_each is not None:
            calls = [rt.bridge.call(self._frame(rt), script.call_tool, each) for each in script.call_arguments_each]
            return json.dumps([_call_result(result) for result in await asyncio.gather(*calls)])
        if script.call_tool is not None:
            arguments = dict(script.call_arguments)
            if script.own_session_argument is not None:
                arguments[script.own_session_argument] = rt.session.id
            result = await rt.bridge.call(self._frame(rt), script.call_tool, arguments)
            return json.dumps(_call_result(result))
        if script.list_reach:
            return ",".join(tool.name for tool in await rt.bridge.list())
        if script.search_reach is not None:
            return ",".join(tool.name for tool in await rt.bridge.search(script.search_reach))
        if script.describe_tool is not None:
            return json.dumps((await rt.bridge.describe(script.describe_tool)).model_dump(by_alias=True))
        if script.report_credentials:
            return json.dumps(
                {
                    name: value.way if isinstance(value, ResolvedConnection) else None
                    for name, value in sorted(rt.credentials.items())
                }
            )
        if script.report_template:
            return f"{rt.template.version}: {rt.template.instructions}"
        return f"{script.reply_prefix}{text}"

    async def _work_result(self, rt: SessionRuntime, work_id: str) -> tuple[str, str | None]:
        """A work's result and its ``result_path``: past the runtime's bound, the whole in a workspace file."""
        size = self._script(rt).background_result_bytes
        if size is None:
            return "done", None
        whole = "r" * size
        bound = rt.event_result_max_bytes
        if len(whole) <= bound:
            return whole, None
        path = f"{WORK_RESULTS_DIR}/{work_id.replace(':', '-')}.out"
        await rt.sandbox.put_file(path, whole.encode())
        return whole[:bound], path

    async def _finishing_frames(self, rt: SessionRuntime) -> list[EngineFrame]:
        frames: list[EngineFrame] = []
        open_work = self._open_work.get(rt.session.id, [])
        count = self._script(rt).finish_works
        ending, self._open_work[rt.session.id] = (
            (open_work, []) if count is None else (open_work[:count], open_work[count:])
        )
        for work_id in ending:
            result, path = await self._work_result(rt, work_id)
            if self._script(rt).work_final:
                frames.append(
                    EngineFrame(
                        event="message.final", frame_id=self._frame(rt), work_id=work_id, text=f"work {work_id}"
                    )
                )
            frames.append(
                EngineFrame(
                    event="background.finished",
                    frame_id=self._frame(rt),
                    work_id=work_id,
                    text=result,
                    result_path=path,
                )
            )
        return frames

    def _worded_work_frames(self, rt: SessionRuntime, *, finished: bool) -> list[EngineFrame]:
        """A work the turn starts and the ``message.final`` and ``usage`` it emits through its runtime; ``finished`` its
        ``background.finished`` after them."""
        work_id = self._frame(rt)
        frames = [
            EngineFrame(event="background.started", frame_id=self._frame(rt), work_id=work_id),
            EngineFrame(event="message.final", frame_id=self._frame(rt), work_id=work_id, text=WORK_WORDS),
            EngineFrame(event="usage", frame_id=self._frame(rt), work_id=work_id, tokens=WORK_TOKENS),
        ]
        if finished:
            frames.append(EngineFrame(event="background.finished", frame_id=self._frame(rt), work_id=work_id))
        else:
            self._open_work.setdefault(rt.session.id, []).append(work_id)
        return frames

    def _work_started_frames(self, rt: SessionRuntime, script: ScriptSettings) -> list[EngineFrame]:
        """The ``background.started`` of each work the script's turn starts, each work open from there."""
        frames: list[EngineFrame] = []
        if script.background:
            for _ in range(script.background_works):
                work_id = self._frame(rt)
                self._open_work.setdefault(rt.session.id, []).append(work_id)
                frames.append(EngineFrame(event="background.started", frame_id=self._frame(rt), work_id=work_id))
        return frames

    async def _answer_frames(
        self, rt: SessionRuntime, script: ScriptSettings, turn_input: ResolvedInput
    ) -> list[EngineFrame]:
        frames = self._work_started_frames(rt, script)
        text = await self._answer_text(rt, script, turn_input.text or "")
        attached = "".join(f" [{_shown_file(item)}]" for item in turn_input.attachments)
        if script.show_unseen:
            attached += "".join(_shown_line(line) for line in turn_input.unseen)
        if script.engine_tool:
            call_id = self._frame(rt)
            frames.append(EngineFrame(event="tool.call", frame_id=self._frame(rt), call_id=call_id))
            frames.append(EngineFrame(event="tool.result", frame_id=self._frame(rt), call_id=call_id, text="tooled"))
        for reply in _replies(f"{text}{attached}", _reply_count(script, turn_input.turn)):
            if script.reasoning:
                frames += [
                    EngineFrame(event="reasoning.delta", frame_id=self._frame(rt), text=word)
                    for word in reply.split(" ")
                ]
            if script.deltas:
                frames += [
                    EngineFrame(event="message.delta", frame_id=self._frame(rt), text=word) for word in reply.split(" ")
                ]
            frames.append(EngineFrame(event="message.final", frame_id=self._frame(rt), text=reply))
        frames.append(self._usage_frame(rt))
        if script.worded_work == "after":
            frames += self._worded_work_frames(rt, finished=True)
        return frames

    def _usage_frame(self, rt: SessionRuntime) -> EngineFrame:
        return EngineFrame(event="usage", frame_id=self._frame(rt), tokens=1)

    async def _present(
        self, rt: SessionRuntime, state: SessionEngineState, frames: list[EngineFrame]
    ) -> AsyncIterator[KindEvent]:
        """Present each frame — a work's through its runtime —, ending the worker once, after the frame of the script's
        event it numbers, counted over the session's turns.

        A frame naming a work is that work's, but for the ``background.started`` the turn yields for the work it starts.
        """
        script = self._script(rt)
        for frame in frames:
            if _of_work(frame):
                await rt.work(str(frame.work_id)).emit(_kind_event(frame))
            else:
                yield _kind_event(frame)
            if frame.event != script.lose_worker_at:
                continue
            presented = self._presented_at_loss_point.get(rt.session.id, 0) + 1
            self._presented_at_loss_point[rt.session.id] = presented
            if presented == script.lose_worker_after and not state.worker_lost:
                await lose_worker(rt.sandbox, state)

    async def _keep(self, rt: SessionRuntime, state: SessionEngineState, frames: list[EngineFrame]) -> None:
        if self._script(rt).lose_worker_at is not None:
            state.frames = frames
            await write_engine_state(rt.sandbox, state)

    async def turn(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        """The turn's events; a turn its engine's end cut ends with its ``usage`` reported with no frame and no figure,
        and a turn run to its end leaves the kind its act between turns where the script names one."""
        async for event in self._turn_events(rt, turn_input):
            yield event
        script = self._script(rt)
        if rt.session.id in self._engine_ended:
            if script.engine_gone_end_seconds:
                await asyncio.sleep(script.engine_gone_end_seconds)  # noqa: TID251 — the script's slow end: a door's stop is read in it
            yield _usage_of_an_ended_engine()
            return
        if "between_turns" in (script.fail_at, script.engine_gone_at, script.engine_event_at):
            self._spawn(rt, self._between_turns(rt))

    async def _turn_events(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        script = self._script(rt)
        interrupted = self._interrupted[rt.session.id] = asyncio.Event()
        if script.malformed is not None:
            yield _malformed_event(script.malformed)
            return
        if await self._reports_engine_gone(rt, "turn"):
            for frame in self._work_started_frames(rt, script):
                yield _kind_event(frame)
            if script.ask is not None:
                await self._raise_ask(rt, script.ask)
            await self._engine_gone(rt)
            await interrupted.wait()
            return
        kept = script.lose_worker_at is not None or script.ask_beside is not None
        state = await read_engine_state(rt.sandbox) if kept else SessionEngineState()
        if rt.session.id in self._acknowledged:
            frames = unacknowledged(state.frames, self._acknowledged.pop(rt.session.id))
        else:
            await self._hold(rt, "turn")
            frames = await self._finishing_frames(rt)
            if script.worded_work == "before":
                frames += self._worded_work_frames(rt, finished=False)
            if script.hold:
                async for event in self._present(rt, state, frames):
                    yield event
                frames = []
                try:
                    await interrupted.wait()
                except asyncio.CancelledError:
                    if script.act_after_hold:
                        await self._act_after_hold(rt, script)
                    raise
                if rt.session.id in self._engine_ended:
                    return
                if script.unanswered_after_hold:
                    yield _kind_event(self._usage_frame(rt))
                    return
            if script.ask is not None:
                async for event in self._present(rt, state, frames):
                    yield event
                frames = []
            if script.ask is not None and script.ask_beside is not None:
                beside = await self._asked_beside_call(rt, script.ask, script.ask_beside, state, interrupted)
                if beside is None:
                    return
                turn_input = ResolvedInput(turn=turn_input.turn, text=beside)
            elif script.ask is not None:
                outcome = await self._asked(rt, script.ask, interrupted)
                if outcome is None:
                    return
                turn_input = ResolvedInput(turn=turn_input.turn, text=outcome.model_dump_json())
            frames += await self._answer_frames(rt, script, turn_input)
            await self._keep(rt, state, frames)
        async for event in self._present(rt, state, frames):
            yield event
        await self._keep(rt, state, [])
        if script.work_ask is not None or script.work_call_tool is not None:
            for frame in frames:
                if frame.event == "background.started":
                    self._spawn(rt, self._act_in_work(rt, str(frame.work_id)))

    async def _act_in_work(self, rt: SessionRuntime, work_id: str) -> None:
        """Once the turn that started ``work_id`` ended, ask through the work and call the script's tool through the
        work's bridge; what the ask raised and what the call returned to the workspace."""
        script = self._script(rt)
        await _until_state(rt, "idle", _TURN_END_SECONDS)
        work = rt.work(work_id)
        acts: dict[str, Any] = {}
        if script.work_ask is not None:
            ask = script.work_ask
            acts |= await _raised_by(
                {
                    "ask": lambda: work.ask(
                        ask.question, ask.answer_format, on_expiry=ask.on_expiry, frame_id=self._frame(rt)
                    )
                }
            )
        if script.work_call_tool is not None:
            result = await work.bridge.call(self._frame(rt), script.work_call_tool, script.work_call_arguments)
            acts["bridge.call"] = _call_result(result)
        await rt.sandbox.put_file(work_acts_path(work_id), json.dumps(acts).encode())

    async def _raise_ask(self, rt: SessionRuntime, ask: ScriptedAsk, asker: Asker | None = None) -> str:
        """Raise ``ask`` through ``asker`` — the turn the engine opened —, else through the session's runtime."""
        expiry_at = None if ask.expiry_seconds is None else datetime.now(UTC) + timedelta(seconds=ask.expiry_seconds)
        return await (rt if asker is None else asker).ask(
            ask.question,
            ask.answer_format,
            schema=ask.schema_,
            on_expiry=ask.on_expiry,
            expiry_at=expiry_at,
            frame_id=self._frame(rt),
        )

    async def _asked(self, rt: SessionRuntime, ask: ScriptedAsk, interrupted: asyncio.Event) -> AskOutcome | None:
        """Ask the turn's question and wait for its end; ``None`` where the turn was interrupted first."""
        return await self._ask_end(rt, await self._raise_ask(rt, ask), interrupted)

    async def _asked_beside_call(
        self,
        rt: SessionRuntime,
        ask: ScriptedAsk,
        call: ScriptedCall,
        state: SessionEngineState,
        interrupted: asyncio.Event,
    ) -> str | None:
        """Ask the turn's question, call ``call`` through the bridge while it waits, then wait for its end: the call's
        result and the ask's end as one reply; ``None`` where the turn was interrupted first.

        The ask and the call are kept in the workspace before the call, so a turn taken up after a lost worker presents
        the same call again and waits on the same ask."""
        if state.asking is None:
            state.asking = AskBesideCall(
                ask_id=await self._raise_ask(rt, ask), call_id=self._frame(rt), tool=call.tool, arguments=call.arguments
            )
            await write_engine_state(rt.sandbox, state)
        asking = state.asking
        result = await rt.bridge.call(asking.call_id, asking.tool, asking.arguments)
        outcome = await self._ask_end(rt, asking.ask_id, interrupted)
        state.asking = None
        await write_engine_state(rt.sandbox, state)
        if outcome is None:
            return None
        return json.dumps({"call": _call_result(result), "ask": outcome.model_dump(mode="json")})

    async def _ask_end(self, rt: SessionRuntime, ask_id: str, interrupted: asyncio.Event) -> AskOutcome | None:
        """Wait for the end of the ask ``ask_id``; ``None`` where the turn was interrupted first."""
        end = self._ask_ends.setdefault(ask_id, asyncio.get_running_loop().create_future())
        stop = asyncio.ensure_future(interrupted.wait())
        try:
            await asyncio.wait({end, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
        return end.result() if end.done() else None

    async def answer(self, rt: SessionRuntime, ask_id: str, outcome: AskOutcome) -> None:
        await self._lose_worker_at(rt, "answer")
        await self._record(rt, "answer")
        end = self._ask_ends.setdefault(ask_id, asyncio.get_running_loop().create_future())
        if not end.done():
            end.set_result(outcome)

    async def interrupt(self, rt: SessionRuntime) -> None:
        interrupted = self._interrupted.get(rt.session.id)
        delay = self._script(rt).interrupt_seconds
        if delay:
            await asyncio.sleep(delay)  # noqa: TID251 — the script's slow interrupt: the holder waits in it
        if await self._reports_engine_gone(rt, "interrupt"):
            await self._engine_gone(rt)
        if interrupted is not None:
            interrupted.set()

    async def fork(self, rt: SessionRuntime, source: SessionSandbox, turn: int | None) -> None:
        # The workspace came from the source, its engine's state with it; no engine runs on the new session yet.
        await mark_engine_up(rt.sandbox, False)
        await self._lose_worker_at(rt, "fork")
        await self._hold(rt, "fork")
        forked_from = rt.session.forked_from
        source_runtime = None if forked_from is None else self._runtimes.get(forked_from.session)
        if source_runtime is not None:
            await self._raise_event_in(rt, "fork", raised_on=source_runtime)
        await self._record(rt, "fork")
        if await self._step(rt, "fork"):
            await rt.sandbox.put_file(".forked-at", str(turn).encode())
        await self._lose_worker_at(rt, "forked")

    async def _lose_worker_at(self, rt: SessionRuntime, point: LossPoint) -> None:
        """End the worker here where the script names ``point`` and the engine has not lost one yet."""
        if self._script(rt).lose_worker_at != point:
            return
        state = await read_engine_state(rt.sandbox)
        if not state.worker_lost:
            await lose_worker(rt.sandbox, state)

    async def rewind(self, rt: SessionRuntime, turn: int) -> RewindResult:
        await self._raise_event_in(rt, "rewind")
        if await self._reports_engine_gone(rt, "rewind"):
            await self._engine_gone(rt)
            raise RuntimeError(self._script(rt).fail_text)
        await self._step(rt, "rewind")
        return RewindResult(files_restored=False)

    async def shutdown(self, rt: SessionRuntime) -> ShutdownResult:
        """Shut the engine down as the script says; the engine's end reported inside it, or from a task of the kind's
        own right after it returned, where the script names it."""
        reports_after = await self._reports_engine_gone(rt, "after_shutdown")
        result = await self._shut_down(rt)
        if reports_after:
            self._spawn(rt, self._engine_gone(rt))
        return result

    async def _shut_down(self, rt: SessionRuntime) -> ShutdownResult:
        script = self._script(rt)
        await self._record(rt, "shutdown")
        if await self._reports_engine_gone(rt, "shutdown"):
            await self._engine_gone(rt)
        await self._raise_event_in(rt, "shutdown")
        await self._lose_worker_at(rt, "shutdown")
        if not await self._fails(rt, script, "shutdown"):
            await mark_engine_up(rt.sandbox, False)
            return ShutdownResult(failure=None)
        if script.shutdown_raises:
            raise RuntimeError(script.fail_text)
        return ShutdownResult(failure=script.fail_text)


def work_acts_path(work_id: str) -> str:
    """The workspace file holding what the work ``work_id``'s acts raised and returned."""
    return f"{WORK_ACTS_DIR}/{work_id.replace(':', '-')}.json"


def _call_result(result: BridgeCallResult) -> dict[str, Any]:
    """A bridge call's result as the engine reports it."""
    return {"ok": result.ok, "result": result.result, "error": result.error}


async def _failing_the_session(rt: SessionRuntime, work: Awaitable[None]) -> None:
    """Await ``work``; where it raises, fail ``rt``'s session with what it raised, the kind's own failure.

    A ``HoldEnded`` of the work ends the task with nothing answered: its act is left to the next holder. A raise of
    ``rt.fail`` ends the task with it.
    """
    try:
        await work
    except HoldEnded:
        return
    except Exception as error:
        await rt.fail(ENGINE_TASK_FAILED_CODE, str(error))


async def _until_state(rt: SessionRuntime, wanted: str, seconds: float) -> None:
    """Return at the loop turn the held record reads ``wanted``; a record that does not within ``seconds`` raises."""
    deadline = asyncio.get_running_loop().time() + seconds
    while rt.session.state != wanted:
        if asyncio.get_running_loop().time() > deadline:
            raise RuntimeError(f"session {rt.session.id} did not read {wanted} within {seconds}s")
        await asyncio.sleep(0)  # noqa: TID251 — one loop turn: the act comes at the turn the holder's write lands


def _opened_origin(script: ScriptSettings, event: EngineEvent) -> EngineOrigin:
    """The origin the engine's ``open_turn`` hands: its event's kind where the engine names it at the open."""
    return EngineOrigin(kind=event.kind if script.engine_event_named in ("open", "both") else None)


def _origin_kind_at_end(script: ScriptSettings, event: EngineEvent) -> str | None:
    """The event's kind the engine hands at its turn's ``end``, where it names it there."""
    return event.kind if script.engine_event_named in ("end", "both") else None


def _usage_of_an_ended_engine() -> KindEvent:
    """The ``usage`` of a turn whose engine ended under it: no frame, no figure."""
    return UsageEvent(data=TurnUsage(input_tokens=None, output_tokens=None, cost_usd=None))


async def _raised_by(acts: dict[str, Callable[[], Awaitable[object]]]) -> dict[str, str | None]:
    """Run each act in order; the text of each one's refusal, ``None`` where it returned."""
    raised: dict[str, str | None] = {}
    for name, act in acts.items():
        try:
            await act()
        except (HoldEnded, RuntimeRefused) as refused:
            raised[name] = str(refused)
        else:
            raised[name] = None
    return raised


def _answered(signal_dir: str, call: asyncio.Future[TurnRuntime]) -> TurnRuntime | None:
    """Write what the ended ``open_turn`` call answered to ``signal_dir``; its turn where it opened one."""
    error = call.exception()
    write_opened(signal_dir, None if error is None else str(error))
    return call.result() if error is None else None


async def _first_opened(
    signal_dir: str, calls: list[asyncio.Future[TurnRuntime]]
) -> tuple[TurnRuntime | None, list[asyncio.Future[TurnRuntime]]]:
    """Wait on the event's ``open_turn`` calls until one opened its turn, writing what each that ended meanwhile
    answered; that turn and the calls still waiting (no turn, where every call raised)."""
    waiting = set(calls)
    while waiting:
        done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        opened = [turn for call in calls if call in done and (turn := _answered(signal_dir, call)) is not None]
        if opened:
            return opened[0], [call for call in calls if call in waiting]
    return None, []


def _reply_count(script: ScriptSettings, turn: int) -> int:
    """How many replies the session's turn ``turn`` sends: its own count in ``replies_by_turn``, else ``replies``."""
    by_turn = script.replies_by_turn
    return by_turn[turn - 1] if turn <= len(by_turn) else script.replies


def _shown_file(item: ResolvedAttachment) -> str:
    """A file as a turn's answer shows it: its path and type, then its conversion's result the same way after
    ``converted:``, or why it could not be converted after ``not converted:``."""
    shown = f"{item.path} {item.media_type}"
    if item.converted is not None:
        shown += f" converted: {_shown_file(item.converted)}"
    if item.conversion_error is not None:
        shown += f" not converted: {item.conversion_error}"
    return shown


def _shown_line(line: UnseenLine) -> str:
    """A thread line as a turn's answer shows it: who said it, its text, and each of its files."""
    files = "".join(f" {_shown_file(item)}" for item in line.attachments)
    return f" [{line.role}: {line.content}{files}]"


def _replies(text: str, count: int) -> list[str]:
    """The turn's replies to ``text``: the text itself where it answers once, else each numbered of ``count``; none for
    a turn that ends with no text."""
    if count == 1:
        return [text]
    return [f"{text} ({number}/{count})" for number in range(1, count + 1)]


def _of_work(frame: EngineFrame) -> bool:
    """Whether a work emits ``frame`` through its runtime: every frame naming a work but the turn's start of it."""
    return frame.work_id is not None and frame.event != "background.started"


def _malformed_event(malformed: Malformed) -> KindEvent:
    if malformed == "frameless":
        return MessageFinalEvent(data=FinalMessage(text="no frame"))
    return cast("KindEvent", UnlistedEvent())


def _kind_event(frame: EngineFrame) -> KindEvent:
    if frame.event == "background.started":
        return BackgroundStartedEvent(
            frame_id=frame.frame_id, data=WorkStarted(work_id=str(frame.work_id), label="scripted")
        )
    if frame.event == "background.finished":
        return BackgroundFinishedEvent(
            frame_id=frame.frame_id,
            data=WorkFinished(work_id=str(frame.work_id), ok=True, result=frame.text, result_path=frame.result_path),
        )
    if frame.event == "tool.call":
        return ToolCallEvent(
            frame_id=frame.frame_id, data=EngineToolCall(call_id=str(frame.call_id), name=ENGINE_TOOL, arguments={})
        )
    if frame.event == "tool.result":
        return ToolResultEvent(
            frame_id=frame.frame_id,
            data=EngineToolResult(call_id=str(frame.call_id), name=ENGINE_TOOL, ok=True, result=frame.text),
        )
    if frame.event == "message.delta":
        return MessageDeltaEvent(frame_id=frame.frame_id, data=MessageText(text=frame.text))
    if frame.event == "reasoning.delta":
        return ReasoningDeltaEvent(frame_id=frame.frame_id, data=MessageText(text=frame.text))
    if frame.event == "message.final":
        return MessageFinalEvent(frame_id=frame.frame_id, data=FinalMessage(text=frame.text))
    return UsageEvent(
        frame_id=frame.frame_id, data=TurnUsage(input_tokens=frame.tokens, output_tokens=frame.tokens, cost_usd=0)
    )


__all__ = [
    "AGENT_FILE",
    "ENDED_TURN_ACTS_FILE",
    "ENGINE_GONE_TEXT",
    "ENGINE_TASK_FAILED_CODE",
    "ENGINE_TOOL",
    "READ_FILE_PREFIX",
    "UNLISTED_EVENT",
    "WORK_ACTS_DIR",
    "WORK_RESULTS_DIR",
    "WORK_TOKENS",
    "WORK_WORDS",
    "EngineEventNamed",
    "EngineGonePoint",
    "EventCall",
    "FailingStep",
    "HeldCall",
    "Malformed",
    "ScriptSettings",
    "ScriptedAsk",
    "ScriptedCall",
    "ScriptedKind",
    "UnlistedEvent",
    "WordedWork",
    "work_acts_path",
]
