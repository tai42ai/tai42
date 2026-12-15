"""One engine life: the parts it is composed of, and its Claude Code."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable, Coroutine, Mapping, Sequence
from functools import partial
from importlib import resources
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

import claude_agent_sdk
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from .asks import Asks
from .background_work import EngineTasks
from .bridge_names import BRIDGE_TOOL_PREFIX
from .bridge_server import BridgeServer
from .conversation import ClientFactory, ConnectPoint, Conversation, ResumeRefused
from .credentials import read_placement
from .delivery import Acknowledged, Delivery
from .engine_log import with_last_lines
from .engine_socket import EngineSocket
from .error_codes import ErrorCode
from .life import live
from .options import build_options
from .permission_callback import PermissionCallback
from .platform_waits import PlatformWaits
from .protocol import (
    AnswerFrame,
    AskRaisedFrame,
    CallResultFrame,
    CredentialsFrame,
    DescribeResultFrame,
    FailFrame,
    FrameError,
    InterruptFrame,
    KeptDownFrame,
    ReachTool,
    RewindFrame,
    RewindResultFrame,
    ShutdownFrame,
    StartFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
)
from .redaction import record_placed_values
from .restart import ClaudeCodeSubprocess, EngineActivity, SubprocessStart
from .rewind import Rewinder, RewindRefused
from .rewind_record import RewindRecord
from .shutdown import RedactOwed, Shutdown
from .task_lineage import TaskLineage
from .turn_drive import TurnDrive
from .turns_ledger import TurnsLedger

#: The platform decides itself whether the session may call a tool of its own, so a rule of Claude Code's allows
#: each. In plan mode Claude Code asks about each all the same.
_PLATFORM_PERMISSIONS: Final = {"blockWritesOutsideWorkingDirectories": True, "allow": [f"{BRIDGE_TOOL_PREFIX}*"]}

_logger = logging.getLogger(__name__)


class Engine:
    """One engine life: the parts it is made of, what each of the holder's frames is for, and its Claude Code."""

    def __init__(
        self,
        start_frame: StartFrame,
        *,
        engine_id: str,
        engine_home: Path,
        workspace: Path,
        make_client: Callable[[ClaudeAgentOptions], ClaudeSDKClient],
        redact_owed: RedactOwed,
    ) -> None:
        """Build the parts, with no Claude Code connected; made under the running loop."""
        self._engine_home = engine_home
        self._workspace = workspace
        self._make_client = make_client
        self._start_options = start_frame.options
        self._is_redacting = start_frame.scrub_transcript
        turns = TurnsLedger(engine_home)
        rewind_record = RewindRecord(engine_home)
        self._conversation = Conversation(
            engine_home=engine_home, workspace=workspace, turns=turns, rewind_record=rewind_record
        )
        self._rewinder = Rewinder(conversation=self._conversation, turns=turns, record=rewind_record)
        self._one_rewind_at_a_time = asyncio.Lock()
        self.delivery = Delivery(engine_id=engine_id, max_body_bytes=start_frame.frame_max_bytes, workspace=workspace)
        lineage = TaskLineage()
        self._tasks = EngineTasks(
            lineage=lineage,
            turn_in_flight=lambda: self._drive.turn_in_flight(),
            read_received=lambda: self._drive.read_received(),
            event_result_max_bytes=start_frame.event_result_max_bytes,
            outbox_dir=workspace / ".outbox",
        )
        self._drive = TurnDrive(
            delivery=self.delivery,
            ledger=turns,
            work=self._tasks,
            lineage=lineage,
            on_message=self._conversation.read_message,
            connect_for_turn=lambda reach: self._subprocess.connect_for_turn(reach),
            on_interrupted=lambda: self._bridge.stop_turn(),
            on_quieter=self._restart_where_due,
            with_log_tail=lambda text: with_last_lines(engine_home, start_frame.log_tail_lines, text),
            turn_timeout_seconds=start_frame.turn_timeout_seconds,
            workspace=workspace,
        )
        platform_waits = PlatformWaits(
            wait_on_platform=self._drive.wait_on_platform, platform_answered=self._drive.platform_answered
        )
        self._asks = Asks(delivery=self.delivery, platform_waits=platform_waits)
        self._bridge = BridgeServer(
            send=self.delivery.send,
            turn_in_flight=self._drive.turn_in_flight,
            work_of=self._tasks.work_of,
            platform_waits=platform_waits,
        )
        self._permissions = PermissionCallback(
            work_of=self._tasks.work_of, turn_in_flight=self._drive.turn_in_flight, send_ask=self._asks.ask
        )
        self._subprocess = ClaudeCodeSubprocess(
            connect=self._connect,
            disconnect=self._disconnect,
            read_activity=self._read_activity,
            login_failed=lambda: False,
        )
        self._shutdown = Shutdown(
            engine_home=engine_home,
            delivery=self.delivery,
            end_acts=self._end_acts,
            disconnect=self._subprocess.disconnect,
            end_turn=self._drive.end_cut_turn,
            redact_owed=redact_owed,
        )
        # The connected client and the reading of its messages, set at each connect: no disconnect precedes one.
        self._client: ClaudeSDKClient
        self._reading: asyncio.Task[None]
        # What runs on a frame or on a fact of the engine's, for as long as it lasts.
        self._acts: set[asyncio.Task[None]] = set()
        self._is_ending = False
        self._failure: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def run(self) -> None:
        """Live until a ``shutdown`` is answered, or raise the first failure of anything the engine does.

        However it ends, no Claude Code subprocess is left.
        """
        ending = asyncio.create_task(self._shutdown.run())
        try:
            await asyncio.wait({ending, self._failure}, return_when=asyncio.FIRST_COMPLETED)
            await (self._failure if self._failure.done() else ending)
        except BaseException:
            ending.cancel()
            await self._end_acts()
            try:
                await self._subprocess.disconnect()
            except Exception:
                # What ended the engine is what its last frame says.
                _logger.exception("the end of Claude Code failed too")
            raise

    # --- The holder's frames ----------------------------------------------------------------

    def open_turn(self) -> int | None:
        """The platform's number of the turn that is open."""
        return self._drive.open_turn

    def acknowledged(self, acknowledged: Acknowledged) -> None:
        """Hand the holder's answer to whoever sent the frame it answers."""
        match acknowledged:
            case Acknowledged(frame=TurnDoneFrame(turn=turn)):
                self._drive.acknowledge_turn_done(turn)
            case Acknowledged(by=TurnOpenedFrame() as opened):
                self._begin(self._drive.run_engine_turn(opened))
            case Acknowledged(by=AskRaisedFrame() as raised):
                self._asks.take_raised(raised)
            case Acknowledged(by=DescribeResultFrame() as described):
                self._bridge.take_describe_result(described)
            case Acknowledged(by=CallResultFrame() as result):
                self._bridge.take_call_result(result)

    def take(self, frame: KeptDownFrame) -> None:
        """Act on a new frame; a ``shutdown`` and a ``rewind`` are answered at their end, every other one here."""
        match frame:
            case ShutdownFrame():
                self._shutdown.take(frame)
                return
            case RewindFrame():
                self._begin(self._rewind(frame))
                return
            case TurnFrame():
                self._begin(self._drive.run_turn(frame))
            case InterruptFrame():
                self._begin(self._drive.interrupt(frame.turn))
            case AnswerFrame():
                if not self._asks.take_answer(frame):
                    self._report(ErrorCode.UNKNOWN_ASK, f"the engine holds no question {frame.ask_id}")
            case CredentialsFrame():
                record_secrets = partial(record_placed_values, self._engine_home) if self._is_redacting else None
                self._subprocess.place(read_placement(self._engine_home, frame, record_secrets=record_secrets))
                self._restart_where_due()
        self.delivery.reply(TakenFrame(id=frame.id))

    def _report(self, code: ErrorCode, message: str) -> None:
        """Write an error on the turn that runs; where none does, it fails the session."""
        if self._drive.runs_turn:
            self._drive.report_error(code, message)
        else:
            self.delivery.send(lambda seq: FailFrame(seq=seq, code=code.value, message=message))

    # --- Claude Code ------------------------------------------------------------------------

    def _read_activity(self) -> EngineActivity:
        return EngineActivity(
            is_idle=self._drive.is_idle, work_open=bool(self._tasks.open_works()), turn_open=self._drive.runs_turn
        )

    def _restart_where_due(self) -> None:
        self._begin(self._subprocess.restart_between_turns())

    def _client_factory(
        self, composed: Mapping[str, Any], environment: Mapping[str, str], *, reach: Sequence[ReachTool] | None
    ) -> ClientFactory:
        """What makes each client, the platform's parts in it; ``reach`` is its turn's, ``None`` outside a turn."""

        def make_client(point: ConnectPoint) -> ClaudeSDKClient:
            # Here, where no other Claude Code runs any more: the bridge forgets what the last one announced.
            if reach is None:
                self._bridge.restart_between_turns()
            else:
                self._bridge.start_in_turn(reach)
            options = build_options(
                composed,
                workspace=self._workspace,
                home=Path.home(),
                credentials=environment,
                cli_path=str(resources.files("claude_agent_sdk") / "_bundled" / "claude"),
                write_log_line=_write_log_line,
                resume=point.resume,
                resume_session_at=point.resume_session_at,
                platform_servers=self._bridge.mcp_servers(),
                platform_permissions=_PLATFORM_PERMISSIONS,
                can_use_tool=self._permissions.decide_tool_call,
                hooks=self._bridge.hook_matchers(),
            )
            return self._make_client(options)

        return make_client

    async def _connect(self, start: SubprocessStart, *, in_turn: bool) -> bool:
        make_client = self._client_factory(
            start.placement.options, start.placement.environment, reach=start.reach if in_turn else None
        )
        if in_turn:
            connected = await self._conversation.connect_in_turn(make_client, self._report_refused_resume)
        else:
            try:
                connected = await self._conversation.connect(make_client)
            except ResumeRefused as refused:
                self._report_refused_resume(refused.error)
                return False
        self._drive.use_subprocess(connected.client, connected.point.transcript.entries)
        self._client = connected.client
        self._reading = asyncio.create_task(self._read_messages())
        self._reading.add_done_callback(self._note_failure)
        return True

    def _report_refused_resume(self, error: FrameError) -> None:
        self._report(ErrorCode.RESUME_FAILED, error.message)

    async def _read_messages(self) -> None:
        await self._drive.read_messages()
        # An exit with no error is the end of the messages alone.
        raise RuntimeError("Claude Code ended by itself")

    async def _disconnect(self) -> None:
        # First: a turn that began in a message read after the disconnect would have no end.
        self._reading.cancel()
        await asyncio.wait({self._reading})
        self._drive.release_subprocess()
        await self._client.disconnect()

    async def _rewind(self, frame: RewindFrame) -> None:
        """Rewind to before the frame's turn, and answer it; one a lost holder left running is waited for."""
        async with self._one_rewind_at_a_time:
            # What Claude Code sent before the frame is read first, a turn of its own may begin in it; nothing is
            # awaited after it until the rewind's disconnect.
            await self._drive.read_received()
            placement = self._subprocess.placement
            # A session can be rewound before any credentials frame of this engine's: the restore calls no model.
            composed = self._start_options if placement is None else placement.options
            environment = {} if placement is None else placement.environment
            try:
                files_restored = await self._rewinder.rewind(
                    frame.turn,
                    files_checkpointed=composed.get("enable_file_checkpointing", False),
                    engine_in_turn=self._drive.holds_engine_turn or not self._drive.is_idle,
                    disconnect=self._subprocess.disconnect,
                    make_client=self._client_factory(composed, environment, reach=None),
                )
            except RewindRefused as refused:
                result = RewindResultFrame(id=frame.id, error=refused.error)
            else:
                result = RewindResultFrame(id=frame.id, files_restored=files_restored)
        self.delivery.reply(result)

    # --- What the engine runs ---------------------------------------------------------------

    def _begin(self, act: Coroutine[Any, Any, None]) -> None:
        """Run ``act`` as a task of its own; once the engine is ending, nothing is begun."""
        if self._is_ending:
            act.close()
            return
        task = asyncio.create_task(act)
        self._acts.add(task)
        task.add_done_callback(self._acts.discard)
        task.add_done_callback(self._note_failure)

    async def _end_acts(self) -> None:
        """Cancel every act, a connect and what it waits on among them, and begin no more.

        One that went on would ask something of a Claude Code that is being disconnected, and fail.
        """
        self._is_ending = True
        acts = set(self._acts)
        for act in acts:
            act.cancel()
        if acts:
            await asyncio.wait(acts)

    def _note_failure(self, task: asyncio.Task[None]) -> None:
        error = None if task.cancelled() else task.exception()
        if error is None:
            return
        if self._failure.done():
            _logger.error("a further failure of the engine's", exc_info=error)
        else:
            self._failure.set_exception(error)


def _write_log_line(line: str) -> None:
    # The daemon's stderr is the engine's log.
    sys.stderr.write(f"{line}\n")


async def run_engine(
    start_frame: StartFrame,
    listening: Callable[[], None],
    *,
    engine_home: Path,
    workspace: Path,
    redact_owed: RedactOwed,
) -> None:
    """Run one engine life on the home, from the listen to its end; ``listening`` is called once its socket accepts."""
    engine_id = str(uuid4())
    engine = Engine(
        start_frame,
        engine_id=engine_id,
        engine_home=engine_home,
        workspace=workspace,
        make_client=ClaudeSDKClient,
        redact_owed=redact_owed,
    )
    socket = EngineSocket(
        engine_home,
        engine_id=engine_id,
        sdk_version=claude_agent_sdk.__version__,
        delivery=engine.delivery,
        handler=engine,
        close_timeout_seconds=start_frame.exec_timeout_seconds,
    )
    await live(engine_home, start_frame, socket, engine.run, listening)
