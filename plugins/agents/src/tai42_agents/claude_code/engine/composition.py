"""One engine life: the parts it is composed of, and its Claude Code."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable, Coroutine, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

import claude_agent_sdk
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIJSONDecodeError,
    Message,
    ResultMessage,
)

from .asks import Asks
from .background_work import EngineTasks
from .bridge_names import BRIDGE_TOOL_PREFIX
from .bridge_server import BridgeServer
from .claude_binary import bundled_claude_path
from .conversation import ClientFactory, Connected, ConnectPoint, Conversation, ResumeRefused
from .credentials import Placement, read_placement
from .delivery import Acknowledged, Delivery
from .engine_log import with_last_lines
from .engine_socket import EngineSocket
from .error_codes import ErrorCode
from .life import live
from .login import (
    LoginReadError,
    LoginState,
    SignInError,
    login_failed_stands,
    mark_login_failed,
    read_login_state,
    sign_in,
)
from .message_table import COST_LIMIT_SUBTYPE
from .options import build_options
from .owner_terminal import refused_for_signin, start_owner_terminal
from .permission_callback import PermissionCallback
from .platform_waits import PlatformWaits
from .protocol import (
    AnswerFrame,
    AskFrame,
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
from .settings_document import refused_settings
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
        self._exec_timeout_seconds = start_frame.exec_timeout_seconds
        self._log_tail_lines = start_frame.log_tail_lines
        self._with_log_tail = partial(with_last_lines, engine_home, start_frame.log_tail_lines)
        self._owner_terminal_name = start_frame.remote_control
        turns = TurnsLedger(engine_home)
        rewind_record = RewindRecord(engine_home)
        self._conversation = Conversation(
            engine_home=engine_home, workspace=workspace, turns=turns, rewind_record=rewind_record
        )
        self._rewinder = Rewinder(conversation=self._conversation, turns=turns, record=rewind_record)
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
            on_message=self._read_message,
            connect_for_turn=lambda reach: self._subprocess.connect_for_turn(reach),
            on_interrupted=lambda: self._bridge.stop_turn(),
            on_quieter=self._restart_where_due,
            begin_act=self._begin,
            with_log_tail=self._with_log_tail,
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
            work_of=self._tasks.work_of,
            turn_in_flight=self._drive.turn_in_flight,
            send_ask=self._asks.ask,
            platform_tool_of=self._bridge.platform_tool,
        )
        self._subprocess = ClaudeCodeSubprocess(
            connect=self._connect,
            disconnect=self._disconnect,
            read_activity=self._read_activity,
            login_failed=lambda: login_failed_stands(engine_home),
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
                    # Whoever asked is gone, so the answer changes nothing.
                    _logger.warning("the end of a question the engine does not hold: %s", frame.ask_id)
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
            is_idle=self._drive.is_idle,
            work_open=bool(self._tasks.open_works()),
            turn_open=self._drive.runs_turn,
            turn_held=self._drive.holds_engine_turn,
        )

    def _restart_where_due(self) -> None:
        self._begin(self._subprocess.restart_between_turns())

    def _client_factory(self, placement: Placement | None, *, reach: Sequence[ReachTool] | None) -> ClientFactory:
        """What makes each client, the platform's parts in it; ``reach`` is its turn's, ``None`` outside a turn.

        With no ``placement`` yet, a client has the options the engine was started with and no credential.
        """

        def make_client(point: ConnectPoint) -> ClaudeSDKClient:
            # Here, where no other Claude Code runs any more: the bridge forgets what the last one announced.
            if reach is None:
                self._bridge.restart_between_turns()
            else:
                self._bridge.start_in_turn(reach)
            options = build_options(
                self._start_options if placement is None else placement.options,
                workspace=self._workspace,
                home=Path.home(),
                credentials={} if placement is None else placement.environment,
                cli_path=bundled_claude_path(),
                write_log_line=_write_log_line,
                runs_on_login=placement is not None and placement.runs_on_login,
                resume=point.resume,
                platform_servers=self._bridge.mcp_servers(),
                platform_permissions=_PLATFORM_PERMISSIONS,
                can_use_tool=self._permissions.decide_tool_call,
                hooks=self._bridge.hook_matchers(),
            )
            return self._make_client(options)

        return make_client

    async def _connect(self, start: SubprocessStart, *, in_turn: bool) -> bool:
        if start.placement.runs_on_login and not await self._have_login(in_turn=in_turn):
            return False
        try:
            connected = await self._connect_client(start, in_turn=in_turn)
        except CLIJSONDecodeError as error:
            # Claude Code wrote a line the SDK cannot take; the client is disconnected.
            text = self._with_log_tail(str(error))
            self._drive.report_error(ErrorCode.ENGINE_RESULT_ERROR, text, ends_turn=in_turn)
            return False
        if connected is None:
            return False
        self._drive.use_subprocess(connected.client, connected.point.transcript.entries)
        self._client = connected.client
        self._reading = asyncio.create_task(self._read_messages())
        self._reading.add_done_callback(self._note_failure)
        return True

    async def _connect_client(self, start: SubprocessStart, *, in_turn: bool) -> Connected | None:
        """The client connected, its owner terminal started.

        ``None`` where the settings were refused, or a resume between turns: it is reported, and no client is left.
        """
        make_client = self._client_factory(start.placement, reach=start.reach if in_turn else None)
        if in_turn:
            connected = await self._conversation.connect_in_turn(make_client, self._report_refused_resume)
        else:
            try:
                connected = await self._conversation.connect(make_client)
            except ResumeRefused as refused:
                self._report_refused_resume(refused.error)
                return None
        try:
            refusal = await refused_settings(connected.client, self._exec_timeout_seconds)
            if refusal is None:
                await self._start_owner_terminal(connected.client, start.placement)
        except BaseException:
            await connected.client.disconnect()
            raise
        if refusal is not None:
            await connected.client.disconnect()
            self._drive.report_error(ErrorCode.ENGINE_RESULT_ERROR, refusal, ends_turn=in_turn)
            return None
        return connected

    def _report_refused_resume(self, error: FrameError) -> None:
        self._report(ErrorCode.RESUME_FAILED, error.message)

    async def _start_owner_terminal(self, client: ClaudeSDKClient, placement: Placement) -> None:
        if self._owner_terminal_name is None:
            return
        if placement.runs_on_login:
            refusal = await start_owner_terminal(client, self._owner_terminal_name, self._exec_timeout_seconds)
        else:
            refusal = refused_for_signin(placement.signin)
        if refusal is not None:
            self._drive.report_error(ErrorCode.REMOTE_CONTROL_REFUSED, refusal)

    async def _read_messages(self) -> None:
        try:
            await self._drive.read_messages()
        except CLIJSONDecodeError as error:
            # Claude Code wrote a line the SDK cannot take, and the SDK reads no more of it. That fails the turn; with
            # none open it is the engine's failure.
            if not await self._drive.fail_turn(str(error)):
                raise
            self._subprocess.lose(error)
            # Waits for the subprocess's end: one that fails is the engine's.
            self._restart_where_due()
            return
        # An exit with no error is the end of the messages alone.
        raise RuntimeError("Claude Code ended by itself")

    def _read_message(self, message: Message) -> None:
        self._conversation.read_message(message)
        self._note_login_failure(message)
        if isinstance(message, ResultMessage) and message.subtype == COST_LIMIT_SUBTYPE:
            self._subprocess.note_cost_limit()

    async def _disconnect(self) -> None:
        # First: a turn that began in a message read after the disconnect would have no end.
        self._reading.cancel()
        await asyncio.wait({self._reading})
        self._drive.release_subprocess()
        await self._client.disconnect()

    async def _rewind(self, frame: RewindFrame) -> None:
        """Rewind to before the frame's turn, and answer it; one a lost holder left running is waited for."""
        # A restart that ended Claude Code in the act would leave the read below waiting for ever.
        async with self._subprocess.held() as end_subprocess:
            # What Claude Code sent before the frame is read first: a turn of its own may begin in it.
            await self._drive.read_received()
            placement = self._subprocess.placement
            # A session can be rewound before any credentials frame of this engine's: the restore calls no model.
            composed = self._start_options if placement is None else placement.options
            try:
                files_restored = await self._rewinder.rewind(
                    frame.turn,
                    files_checkpointed=composed.get("enable_file_checkpointing", False),
                    engine_in_turn=self._drive.holds_engine_turn or not self._drive.is_idle,
                    disconnect=end_subprocess,
                    make_client=self._client_factory(placement, reach=None),
                )
            except RewindRefused as refused:
                result = RewindResultFrame(id=frame.id, error=refused.error)
            else:
                result = RewindResultFrame(id=frame.id, files_restored=files_restored)
        self.delivery.reply(result)

    # --- The Claude sign-in -----------------------------------------------------------------

    async def _have_login(self, *, in_turn: bool) -> bool:
        """Whether Claude Code has a login to run on; in a turn, the person is asked for the one it lacks."""
        binary = bundled_claude_path()
        bounds = (self._exec_timeout_seconds, self._log_tail_lines)
        try:
            if await read_login_state(self._engine_home, binary, *bounds) is LoginState.PRESENT:
                return True
            if not in_turn:
                return False
            await sign_in(self._engine_home, binary, self._ask_for_code, *bounds)
        except (LoginReadError, SignInError) as error:
            if in_turn:
                self._drive.report_error(ErrorCode.LOGIN_FAILED, str(error), ends_turn=True)
            else:
                # Nothing is lost: the next turn's connect reads the login again, and says what it finds.
                _logger.warning("no Claude Code is connected between turns: %s", error)
            return False
        return True

    async def _ask_for_code(self, question: str, answer_format: str) -> AnswerFrame:
        turn = await self._drive.turn_in_flight()
        end = await self._asks.ask(
            lambda seq: AskFrame(seq=seq, turn=turn, question=question, answer_format=answer_format)
        )
        if isinstance(end, AnswerFrame):
            return end
        raise SignInError(end.error)

    def _note_login_failure(self, message: Message) -> None:
        """Record that the login Claude Code runs on was refused: the next turn's connect asks for another."""
        started = self._subprocess.started
        if (
            isinstance(message, AssistantMessage)
            and message.error == "authentication_failed"
            and started is not None
            and started.placement.runs_on_login
        ):
            mark_login_failed(self._engine_home)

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
        if not self._failure.done():
            self._failure.set_exception(error)
        elif error is not self._failure.exception():
            # Each act that meets the loss of Claude Code raises the one error it was lost by.
            _logger.error("a further failure of the engine's", exc_info=error)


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
