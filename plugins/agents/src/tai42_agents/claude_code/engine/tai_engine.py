"""The engine inside the sandbox session: ``python3 -m engine.tai_engine <command>``, run from the engine's home.

``start`` brings a daemon up on the home, ``attach`` is a relay to it, and ``settle`` pays what an ended one
left owed. The directory of this module has no ``__init__.py``: it is run inside the session, and is no module
of the server's, which holds no Agent SDK.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable, Coroutine, Sequence
from importlib import resources
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

import claude_agent_sdk
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, TaskStartedMessage

from .asks import Asks
from .credentials import read_placement
from .delivery import Acknowledged, Delivery
from .engine_socket import EngineSocket
from .error_codes import ErrorCode
from .life import live, start
from .message_table import TaskMessage
from .options import build_options
from .protocol import (
    AnswerFrame,
    AskRaisedFrame,
    CredentialsFrame,
    FailFrame,
    FrameError,
    InterruptFrame,
    KeptDownFrame,
    ShutdownFrame,
    StartFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
)
from .relay import relay
from .restart import ClaudeCodeSubprocess, EngineActivity, SubprocessStart
from .shutdown import Shutdown, settle
from .turn_drive import Binding, BoundEvent, TurnDrive
from .turns_ledger import TurnsLedger

#: The working directory of every command; relative, since the kernel bounds the length of a socket's path.
_ENGINE_HOME: Final = Path()
_WORKSPACE: Final = Path("/workspace")

_USAGE: Final = "usage: python3 -m engine.tai_engine start|attach|settle"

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
    ) -> None:
        """Build the parts, with no Claude Code connected; made under the running loop."""
        self._engine_home = engine_home
        self._workspace = workspace
        self._make_client = make_client
        self.delivery = Delivery(engine_id=engine_id, max_body_bytes=start_frame.frame_max_bytes, workspace=workspace)
        self._drive = TurnDrive(
            delivery=self.delivery,
            ledger=TurnsLedger(engine_home),
            work=_UnkeptTasks(),
            on_message=lambda message: None,
            connect_for_turn=lambda reach: self._subprocess.connect_for_turn(reach),
            on_interrupted=lambda: None,
            on_quieter=self._restart_where_due,
            turn_timeout_seconds=start_frame.turn_timeout_seconds,
            workspace=workspace,
        )
        self._asks = Asks(
            delivery=self.delivery,
            wait_on_platform=self._drive.wait_on_platform,
            platform_answered=self._drive.platform_answered,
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
            end_sign_in=self._end_acts,
            disconnect=self._subprocess.disconnect,
            interrupt_turn=self._drive.end_cut_turn,
            redact_owed=_redact_owed,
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

    def take(self, frame: KeptDownFrame) -> None:
        """Act on a new frame; a ``shutdown`` is answered at its end, every other one here."""
        match frame:
            case ShutdownFrame():
                self._shutdown.take(frame)
                return
            case TurnFrame():
                self._begin(self._drive.run_turn(frame))
            case InterruptFrame():
                self._begin(self._drive.interrupt(frame.turn))
            case AnswerFrame():
                if not self._asks.take_answer(frame):
                    self._report(ErrorCode.UNKNOWN_ASK, f"the engine holds no question {frame.ask_id}")
            case CredentialsFrame():
                self._subprocess.place(read_placement(self._engine_home, frame, record_secrets=None))
                self._restart_where_due()
            case _:
                raise RuntimeError(f"the engine does not act on a {type(frame).__name__}")
        self.delivery.reply(TakenFrame(id=frame.id))

    def _report(self, code: ErrorCode, message: str) -> None:
        """Write an error on the turn that runs; where none does, it fails the session."""
        if self._drive.runs_turn:
            self._drive.report_error(code, message)
        else:
            self.delivery.send(lambda seq: FailFrame(seq=seq, code=code.value, message=message))

    # --- Claude Code ------------------------------------------------------------------------

    def _read_activity(self) -> EngineActivity:
        return EngineActivity(state=self._drive.state, work_open=False, turn_open=self._drive.runs_turn)

    def _restart_where_due(self) -> None:
        self._begin(self._subprocess.restart_between_turns())

    async def _connect(self, start: SubprocessStart, *, in_turn: bool) -> bool:
        options = build_options(
            start.placement.options,
            workspace=self._workspace,
            home=Path.home(),
            credentials=start.placement.environment,
            cli_path=str(resources.files("claude_agent_sdk") / "_bundled" / "claude"),
            write_log_line=_write_log_line,
        )
        client = self._make_client(options)
        await client.connect()
        self._drive.use_subprocess(client, ())
        self._client = client
        self._reading = asyncio.create_task(self._read_messages())
        self._reading.add_done_callback(self._note_failure)
        return True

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


class _UnkeptTasks:
    """The engine's tasks where no work of theirs is kept: none makes an event, and none is open."""

    async def read(self, message: TaskMessage, turn_in_flight: int | None) -> Sequence[BoundEvent]:
        return ()

    def open_work_of(self, task_id: str | None) -> Binding | None:
        return None

    async def refuse_start(self, message: TaskStartedMessage) -> None:
        return


def _redact_owed() -> FrameError | None:
    """Redact the kept store where that is owed; with no placed value recorded, it never is."""
    return None


def _write_log_line(line: str) -> None:
    # The daemon's stderr is the engine's log.
    sys.stderr.write(f"{line}\n")


# --- The commands ---------------------------------------------------------------------------


def _run_daemon(start_frame: StartFrame, listening: Callable[[], None]) -> None:
    asyncio.run(_live(start_frame, listening))


async def _live(start_frame: StartFrame, listening: Callable[[], None]) -> None:
    engine_id = str(uuid4())
    engine = Engine(
        start_frame,
        engine_id=engine_id,
        engine_home=_ENGINE_HOME,
        workspace=_WORKSPACE,
        make_client=ClaudeSDKClient,
    )
    socket = EngineSocket(
        _ENGINE_HOME,
        engine_id=engine_id,
        sdk_version=claude_agent_sdk.__version__,
        delivery=engine.delivery,
        handler=engine,
        close_timeout_seconds=start_frame.exec_timeout_seconds,
    )
    await live(_ENGINE_HOME, start_frame, socket, engine.run, listening)


def main(arguments: Sequence[str]) -> int:
    """Run the command of ``arguments``, and return the process's exit status."""
    match arguments:
        case ["start"]:
            return start(_ENGINE_HOME, sys.stdin.buffer.read(), _run_daemon)
        case ["attach"]:
            return relay(_ENGINE_HOME)
        case ["settle"]:
            return settle(_ENGINE_HOME, _redact_owed)
        case _:
            sys.stderr.write(f"{_USAGE}\n")
            return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
