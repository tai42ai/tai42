"""The holder's side of the delivery rule: over any number of relays, no frame is lost and none is acted on twice.

Each new relay begins with both sides saying what they have. This side's ``attach`` names what the log holds of the
engine's frames and what this side was handed since, which the engine presents no more; the engine's ``hello`` names
those whose answer it has not read, which is sent again. A write that returned is no proof: a relay that ends loses
what it did not carry. A down frame with an ``id`` is kept until the engine's reply names it, and sent again on each new
relay, after the answers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shlex
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from dataclasses import dataclass, field, replace
from typing import Any, Final

from tai42_contract.agent_kinds import HoldEnded, RuntimeRefused, SessionRuntime
from tai42_contract.sandbox import SandboxError, SessionSandbox

from tai42_agents.claude_code.declaration import engine_home
from tai42_agents.claude_code.engine.codec import ProtocolFault, frame_id, split_frame_id, write_down_frame
from tai42_agents.claude_code.engine.engine_socket import SOCKET_NAME
from tai42_agents.claude_code.engine.env_prefix import ENV_PREFIX
from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import (
    AckFrame,
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    AttachFrame,
    CallFrame,
    CallResultFrame,
    CredentialsFrame,
    DescribeFrame,
    DescribeResultFrame,
    DownFrame,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FatalFrame,
    FiguresFrame,
    HelloFrame,
    InterruptFrame,
    RewindFrame,
    RewindResultFrame,
    ShutdownFrame,
    ShutdownResultFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
    UpFrame,
)
from tai42_agents.claude_code.engine.relay import OUTPUT_BOUND_VARIABLE
from tai42_agents.claude_code.kind.relay import Relay, RelayEnd, RelaySettings
from tai42_agents.claude_code.settings import EXEC_BOUND_PASSED

logger = logging.getLogger(__name__)

#: The end of an engine that left no ``fatal``.
ENGINE_ENDED: Final = "the engine's process ended unexpectedly; the next turn starts it again"

RELAY_CLOSED: Final = "the engine's relay was closed"

HOLD_ENDED: Final = "the session's hold ended"

RELAY_KILLED: Final = f"the relay's output {EXEC_BOUND_PASSED}"

#: A frame kept until the engine's reply names its ``id``.
KeptFrame = TurnFrame | InterruptFrame | AnswerFrame | CredentialsFrame | RewindFrame | ShutdownFrame
Reply = TakenFrame | RewindResultFrame | ShutdownResultFrame
#: A frame the log holds once the kind acted on it, its act's return.
LoggedFrame = EventFrame | TurnDoneFrame
#: A frame whose act ends in an answer of its own, given to ``Delivery.answer``.
AskingFrame = CallFrame | DescribeFrame | AskFrame | EngineTurnFrame
Answer = CallResultFrame | DescribeResultFrame | AskRaisedFrame | TurnOpenedFrame


class EngineGoneError(Exception):
    """The engine's end: no engine accepts a relay's join. The text is the cause a person reads.

    ``shut_down`` says the holder's own ``shutdown`` ended it.
    """

    def __init__(self, message: str, *, shut_down: bool = False) -> None:
        """Take the text and whose end it is."""
        super().__init__(message)
        self.shut_down = shut_down


class RelayFailedError(Exception):
    """The relays ended on a failure of the kind's own, no end of the engine: its code, and its message as text."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        """Take the failure's code and message."""
        super().__init__(message)
        self.code = code


class HoldDroppedError(Exception):
    """The session's hold, or its compute, ended under the relays."""


class DeliveryEndedError(Exception):
    """The relays ended for good while a member waited for its reply.

    ``cause`` is the end: ``EngineGoneError``, ``RelayFailedError``, ``HoldDroppedError``, or what an act raised.
    """

    def __init__(self, cause: BaseException) -> None:
        """Take the cause, its text as this one's."""
        super().__init__(str(cause))
        self.cause = cause


class UnsendableFrameError(Exception):
    """A down frame holds a value JSON has no form for; the text says which, and nothing was sent."""


@dataclass(frozen=True, kw_only=True)
class DeliveryActs:
    """What the kind does with what the engine sends, and with the relays' end; each is given the hold's runtime.

    ``act`` is given the frame and its id, which names it over every engine life, and is awaited before the next frame
    is read. It returns for a ``LoggedFrame`` once the log holds it, and for an ``AskingFrame`` once its act is
    started, through ``Delivery.act_beside`` where the act goes on beside the reading. What it raises ends the relays
    and is ``act_failed``'s. ``fail`` is the engine's ``fail``, acted on as ``act`` is. A ``HoldEnded`` any act raises
    ends the relays as the hold's end: its frame is answered nothing and acknowledged by nothing, and no end is
    reported.

    ``engine_gone``, with the cause of an engine's end no ``shutdown`` asked for, ``relays_failed``, with the code and
    message of a failure of the relays' own, and ``act_failed`` are called once the relays ended and the waiting
    members are released; a ``RuntimeRefused`` of such a report is logged, a ``HoldEnded`` ends it with the hold, and
    any other error it raises is raised from the relays' end. ``relay_killed`` returns whether the next relay is
    started; where it is not, the relays end and ``relays_failed`` is told. None of these four is called inside
    ``Delivery.end_unreported``.
    """

    act: Callable[[SessionRuntime, LoggedFrame | AskingFrame | FiguresFrame, str], Awaitable[None]]
    fail: Callable[[SessionRuntime, FailFrame], Awaitable[None]]
    engine_gone: Callable[[SessionRuntime, str], Awaitable[None]]
    relays_failed: Callable[[SessionRuntime, ErrorCode, str], Awaitable[None]]
    relay_killed: Callable[[SessionRuntime, str], Awaitable[bool]]
    act_failed: Callable[[SessionRuntime, BaseException], Awaitable[None]]


@dataclass
class _Kept:
    frame: KeptFrame
    data: bytes
    #: The frame is for the engine the relays join, and is dropped with it; any other waits for the next engine.
    of_engine: bool


@dataclass
class _Engine:
    """What was done with the frames of one engine life."""

    engine_id: str
    #: The highest ``seq`` of the frames acknowledged by ``ack``, which arrive in ``seq`` order.
    acted_through: int = 0
    #: The answer's bytes, or ``None`` while there is none, by the id of each ``AskingFrame`` acted on whose answer no
    #: ``hello`` has shown to be read.
    answers: dict[str, bytes | None] = field(default_factory=dict)


class Delivery:
    """The frames in flight of one hold, over one relay after another."""

    def __init__(self, runtime: SessionRuntime, acts: DeliveryActs) -> None:
        """Start with no relay and nothing kept."""
        self._loop = asyncio.get_running_loop()
        self._runtime = runtime
        self._acts = acts
        self._kept: dict[str, _Kept] = {}
        self._waiting: dict[str, asyncio.Future[Reply]] = {}
        self._engine: _Engine | None = None
        self._fatal: str | None = None
        # The relay frames are written to: none between two relays, and none until the kept frames are sent again.
        self._relay: Relay | None = None
        self._writing = asyncio.Lock()
        self._reading: asyncio.Task[None] | None = None
        # Ends the reading at the hold's end.
        self._watching: asyncio.Task[None] | None = None
        # The end, and whether it reached the acts.
        self._ended: asyncio.Future[tuple[BaseException, bool]] | None = None
        self._end_is_unreported = False
        # The acts beside the reading, kept while they run.
        self._beside: set[asyncio.Task[None]] = set()
        # The failure of an act beside the reading that the reading's cancel ends the relays on.
        self._failed_beside: BaseException | None = None

    # --- The relays -------------------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        """Whether relays are kept up, each started again where the one before it ended."""
        return self._reading is not None

    @property
    def left_engine_up(self) -> bool:
        """Whether the last relays ended by a failure that says no end of the engine, and the engine may still be up.

        No join since found it gone, and no relays are kept up since.
        """
        if self.is_open or self._ended is None:
            return False
        cause, _ = self._ended.result()
        return not isinstance(cause, EngineGoneError | HoldDroppedError)

    async def open(self, attach: AttachFrame, settings: RelaySettings, *, home: str) -> HelloFrame:
        """Join the engine and keep a relay to it until the relays end for good; the engine's ``hello``.

        ``attach`` is what the log holds of the engine's frames. ``home`` is the session's home, the engine's under it.
        The engine's socket is looked for there first. The relay is a command of the engine's code, which only a start
        or a settle writes: on a home that has none the relay fails, and would tell nothing of the engine.

        Raises ``EngineGoneError`` where there is no socket or no engine accepts the join, ``ProtocolFault`` where the
        look fails or no ``hello`` can be read, the relay's own failure among it, and ``HoldDroppedError`` where the
        hold ends first; none is reported through the acts. An engine found gone is the relays' end from then.
        """
        if self.is_open:
            raise RuntimeError("the session's relay is open")
        try:
            relay, hello = await self._join_within_hold(attach, settings, home)
        except EngineGoneError as gone:
            self._ended = self._loop.create_future()
            self._end(gone)
            raise
        self._ended = self._loop.create_future()
        reading = self._reading = asyncio.create_task(self._keep_reading(relay, attach, settings, home))
        self._watching = asyncio.create_task(self._end_at_hold_end(reading))
        return hello

    async def _join_within_hold(
        self, attach: AttachFrame, settings: RelaySettings, home: str
    ) -> tuple[Relay, HelloFrame]:
        joining = asyncio.ensure_future(self._look_and_join(attach, settings, home))
        ending = asyncio.ensure_future(self._runtime.wait_hold_end())
        try:
            await asyncio.wait([joining, ending], return_when=asyncio.FIRST_COMPLETED)
        finally:
            ending.cancel()
            if not joining.done():
                # The join's own cancel closes the relay it started.
                joining.cancel()
                await asyncio.wait([joining])
        if joining.cancelled():
            raise HoldDroppedError(HOLD_ENDED)
        return joining.result()

    async def _end_at_hold_end(self, reading: asyncio.Task[None]) -> None:
        await self._runtime.wait_hold_end()
        reading.cancel()

    async def close(self) -> None:
        """End the relays, with nothing reported; every down frame not taken stays kept."""
        reading = self._reading
        if reading is not None:
            reading.cancel()
            await asyncio.wait([reading])
            # A task cancelled before its first step ran none of its own ending.
            if self._relay is not None:
                await self._relay.close()
                self._relay = None
                self._end(HoldDroppedError(RELAY_CLOSED))

    async def wait_end(self) -> BaseException | None:
        """Wait until the relays end for good; the end as ``DeliveryEndedError.cause`` gives it.

        ``None`` where no ``open`` came before.
        """
        return None if self._ended is None else (await asyncio.shield(self._ended))[0]

    async def wait_unreported_end(self) -> BaseException | None:
        """Wait until the relays end for good; the end where it reached none of the acts, ``None`` where it did.

        ``None`` too where no ``open`` came before.
        """
        if self._ended is None:
            return None
        cause, reported = await asyncio.shield(self._ended)
        return None if reported else cause

    @contextlib.contextmanager
    def end_unreported(self) -> Iterator[None]:
        """Leave the relays' end to the caller, who reads it from a ``request`` or ``wait_end``.

        Inside, no act is told of the end, and a relay the sandbox kills is the end.
        """
        self._end_is_unreported = True
        try:
            yield
        finally:
            self._end_is_unreported = False

    def act_beside(self, asked: str, act: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run ``act``, the act on the frame of the id ``asked``, beside the reading; its task.

        It is started at once: what it does before its first wait is done before the next frame is read. Every end of
        it but its cancel that leaves the frame unanswered is its failure, and ends the relays of the engine that asked
        as a raise of ``act`` does; a failure no engine waits on, or with those relays ending or ended, is logged, a
        ``HoldEnded`` as the hold's end.
        """
        task = asyncio.Task(act, loop=self._loop, eager_start=True)
        self._beside.add(task)
        task.add_done_callback(lambda ended: self._act_beside_ended(asked, ended))
        return task

    def _act_beside_ended(self, asked: str, task: asyncio.Task[None]) -> None:
        self._beside.discard(task)
        if task.cancelled() or (error := task.exception()) is None:
            return
        engine = self._engine
        if engine is None or asked not in engine.answers or engine.answers[asked] is not None:
            _log_failed_beside(error, "the act on %s failed with no engine waiting for its answer", asked)
            return
        # The engine presents the frame again on the next relay, as after a raise of ``act``.
        del engine.answers[asked]
        reading = self._reading
        if reading is None or self._failed_beside is not None:
            _log_failed_beside(error, "the act on %s failed with the engine's relays ending or ended", asked)
            return
        self._failed_beside = error
        reading.cancel()

    def _require_hold(self) -> None:
        """Raise ``HoldDroppedError`` once the hold has ended: nothing is acted on, written or joined from then."""
        if self._runtime.hold_ended:
            raise HoldDroppedError(HOLD_ENDED)

    def _sandbox(self) -> SessionSandbox:
        self._require_hold()
        try:
            return self._runtime.sandbox
        except Exception as error:
            raise HoldDroppedError(str(error)) from error

    async def _fetch(self, path: str) -> bytes:
        return await self._sandbox().get_file(path)

    async def _look_and_join(self, attach: AttachFrame, settings: RelaySettings, home: str) -> tuple[Relay, HelloFrame]:
        look = f"test -S {shlex.quote(f'{engine_home(home)}/{SOCKET_NAME}')}"
        try:
            looked = await self._sandbox().exec(["sh", "-c", look], timeout_seconds=settings.exec_timeout_seconds)
        except SandboxError as error:
            raise ProtocolFault("the engine's socket could not be looked for", str(error).encode()) from error
        if looked.exit_code == 1:
            raise self._engine_gone()
        return await self._join(attach, settings, home)

    async def _join(self, attach: AttachFrame, settings: RelaySettings, home: str) -> tuple[Relay, HelloFrame]:
        """Start relays until one gives the engine's ``hello``, and send the kept frames on it."""
        while True:
            sandbox, expires_at = self._sandbox(), self._runtime.session.expires_at
            try:
                relay = await Relay.start(sandbox, home, settings, expires_at=expires_at)
            except SandboxError as error:
                raise _no_relay(str(error)) from error
            try:
                hello = await self._greet(relay, attach)
                if hello is not None:
                    await self._resume(relay, hello)
                    return relay, hello
            except BaseException:
                self._relay = None
                await relay.close()
                raise
            await relay.close()

    async def _greet(self, relay: Relay, attach: AttachFrame) -> HelloFrame | None:
        """The engine's ``hello``, or ``None`` where the relay ended before it and the next may give it."""
        with contextlib.suppress(SandboxError):  # A relay that takes no input has ended, which the read gives.
            await relay.write(write_down_frame(self._with_what_was_handed(attach)))
        while (frame := await relay.read(self._fetch)) is not None:
            if isinstance(frame, HelloFrame):
                return frame
            if not isinstance(frame, FatalFrame):
                raise ProtocolFault("a frame before the engine's hello", frame.type.encode())
            self._fatal = frame.message
        if relay.end is RelayEnd.KILLED:
            raise ProtocolFault("the relay was killed before the engine's hello", RELAY_KILLED.encode())
        if relay.end is RelayEnd.OUTPUT_BOUND:
            raise _no_frame_fits()
        if relay.end is RelayEnd.FAILED:
            raise _no_relay(str(relay.failure))
        if relay.end is RelayEnd.REFUSED:
            raise self._engine_gone()
        return None

    def _with_what_was_handed(self, attach: AttachFrame) -> AttachFrame:
        """``attach`` with what this side remembers of the engine life.

        The log's word on a frame this side was handed stands. This side's memory of a later one, whether or not
        it wrote a row, or an answer it holds, takes the place of the log's older word.
        """
        engine = self._engine
        if engine is None:
            return attach
        if attach.acknowledged is not None:
            engine_id, logged_through = split_frame_id(attach.acknowledged)
            if engine_id == engine.engine_id:
                # A frame whose act failed after its write.
                engine.acted_through = max(engine.acted_through, logged_through)
        acted_through = engine.acted_through
        turn = attach.turn
        return replace(
            attach,
            acknowledged=frame_id(engine.engine_id, acted_through) if acted_through else attach.acknowledged,
            turn=None if turn is not None and turn.frame_id in engine.answers else turn,
            asks=[ask for ask in attach.asks if ask.frame_id not in engine.answers],
            held=list(engine.answers),
        )

    async def _resume(self, relay: Relay, hello: HelloFrame) -> None:
        engine = self._engine
        if engine is None or engine.engine_id != hello.engine_id:
            self._forget_engine()
            engine = self._engine = _Engine(hello.engine_id)
        else:
            unanswered = set(hello.unanswered)
            engine.answers = {asked: answer for asked, answer in engine.answers.items() if asked in unanswered}
        async with self._writing:
            self._relay = relay
            # A kept frame may name what an answer gave the engine: an ask's id, or the number of a turn it began.
            for answer in [answer for answer in engine.answers.values() if answer is not None]:
                await self._write(answer)
            for kept in self._kept.values():
                await self._write(kept.data)
                kept.of_engine = True

    def _engine_gone(self) -> EngineGoneError:
        shut_down = any(kept.of_engine and isinstance(kept.frame, ShutdownFrame) for kept in self._kept.values())
        gone = EngineGoneError(self._fatal or ENGINE_ENDED, shut_down=shut_down)
        self._forget_engine()
        return gone

    def _forget_engine(self) -> None:
        """Drop what was for an engine that ended."""
        self._engine = None
        self._fatal = None
        self._kept = {kept_id: kept for kept_id, kept in self._kept.items() if not kept.of_engine}

    # --- Down frames ------------------------------------------------------------------------

    async def post(self, frame: KeptFrame, *, wanted: Callable[[], bool] | None = None) -> bool:
        """Send ``frame``, on the next relay where there is none now, and keep it until the engine took it.

        Whether the frame was sent and kept: where ``wanted`` is given, only where it returns true once the frame is
        next to be written. A ``CredentialsFrame`` takes the place of an earlier one no member waits on.
        """
        data = _frame_data(frame)
        async with self._writing:
            if wanted is not None and not wanted():
                return False
            if isinstance(frame, CredentialsFrame):
                self._drop_credentials()
            self._kept[frame.id] = _Kept(frame, data, of_engine=self.is_open)
            await self._write(data)
        return True

    def _drop_credentials(self) -> None:
        # The files an earlier frame tells of are written over: the engine would miss a secret it names.
        self._kept = {
            kept_id: kept
            for kept_id, kept in self._kept.items()
            if kept_id in self._waiting or not isinstance(kept.frame, CredentialsFrame)
        }

    async def request(self, frame: KeptFrame) -> Reply | None:
        """``post`` the frame and wait for the engine's reply to it.

        ``None`` with no relays kept up: the frame waits for the next ``open``. Raises ``DeliveryEndedError`` where the
        relays end for good before the reply.
        """
        if not self.is_open:
            await self.post(frame)
            return None
        reply = self._loop.create_future()
        self._waiting[frame.id] = reply
        try:
            await self.post(frame)
            return await reply
        finally:
            self._waiting.pop(frame.id, None)

    def drop_turn(self, turn: int) -> None:
        """Send the ``turn`` frame of ``turn``, which ended, no more where the engine has not taken it."""
        self._kept = {
            kept_id: kept
            for kept_id, kept in self._kept.items()
            if not (isinstance(kept.frame, TurnFrame) and kept.frame.turn == turn)
        }

    def is_waited_for(self, asked: str) -> bool:
        """Whether the engine the relays are kept up to still waits for the answer to the frame of the id ``asked``."""
        return self.is_open and self._engine is not None and asked in self._engine.answers

    async def answer(self, asked: str, answer: Answer) -> None:
        """Give the engine the answer to the frame of the id ``asked``, as ``act`` was given it.

        It is kept until the engine's ``hello`` on a later relay shows it read, and sent again where it was not.

        Raises ``UnsendableFrameError`` with the frame still unanswered: the caller answers with that failure.
        """
        data = _frame_data(answer)
        engine = self._engine
        if engine is None or asked not in engine.answers:
            return  # The engine that asked has ended, or waits for this answer no more.
        engine.answers[asked] = data
        async with self._writing:
            if self._engine is engine:
                await self._write(data)

    async def _write(self, data: bytes) -> None:
        # Once the hold ended the frame is the next holder's.
        if self._relay is None or self._runtime.hold_ended:
            return
        # A relay that takes no more has ended: the next carries what is kept, and its ``attach`` acknowledges the
        # events acted on.
        with contextlib.suppress(SandboxError):
            await self._relay.write(data)

    # --- Up frames --------------------------------------------------------------------------

    async def _keep_reading(self, relay: Relay, attach: AttachFrame, settings: RelaySettings, home: str) -> None:
        """Read one relay after another until they end for good, and report that end."""
        try:
            try:
                while await self._read(relay):
                    self._relay = None
                    await relay.close()
                    relay, _ = await self._join(attach, settings, home)
            finally:
                self._relay = None
                await relay.close()
        except asyncio.CancelledError:
            failed, self._failed_beside = self._failed_beside, None
            task = asyncio.current_task()
            # A cancel beside the act's failure (a close, the hold's end) is the hold's end.
            if failed is None or (task is not None and task.uncancel() > 0):
                if failed is not None:
                    _log_failed_beside(failed, "an act failed as the session's hold ended the engine's relays")
                self._end(HoldDroppedError(HOLD_ENDED if self._runtime.hold_ended else RELAY_CLOSED))
                raise
            await self._end_and_report(_relays_end(failed))
        except (KeyboardInterrupt, SystemExit):
            # asyncio raises these out of the loop, which ends with them.
            raise
        except BaseException as error:
            await self._end_and_report(_relays_end(error))
        else:
            self._forget_engine()
            self._end(EngineGoneError("the engine was shut down", shut_down=True))

    def _end(self, cause: BaseException, *, reported: bool = False) -> None:
        self._reading = None
        if self._watching is not None:
            self._watching.cancel()
            self._watching = None
        if self._ended is None:
            raise RuntimeError("an end follows no open of the delivery")
        self._ended.set_result((cause, reported))
        for reply in self._waiting.values():
            if not reply.done():
                reply.set_exception(DeliveryEndedError(cause))

    async def _end_and_report(self, error: BaseException) -> None:
        end = self._hold_end(error)
        if self._end_is_unreported or (isinstance(error, EngineGoneError) and error.shut_down):
            self._end(end)
            return
        if isinstance(end, HoldDroppedError):
            self._end(end)
            _log_hold_end(error)
            return
        self._end(end, reported=True)
        try:
            if isinstance(error, EngineGoneError):
                await self._acts.engine_gone(self._runtime, str(error))
            elif isinstance(error, RelayFailedError):
                await self._acts.relays_failed(self._runtime, error.code, str(error))
            else:
                await self._acts.act_failed(self._runtime, error)
        except HoldEnded as cut:
            # The next holder finds the engine's state itself.
            logger.info(
                "session %s: the engine's relay ended (%s), and its report was cut by the hold's end: %s",
                self._runtime.session.id,
                error,
                cut,
            )
        except RuntimeRefused:
            # Refused during ``start``, where the contract takes no report of an engine's end, ``fail`` included: no
            # other report is left.
            logger.exception("session %s: the end of the engine's relay was not reported", self._runtime.session.id)

    def _hold_end(self, error: BaseException) -> BaseException:
        """The hold's end where the hold or its compute is gone or ``error`` is an act it cut; ``error`` otherwise."""
        try:
            self._sandbox()
        except HoldDroppedError as dropped:
            return dropped
        if isinstance(error, HoldEnded):
            dropped = HoldDroppedError(str(error))
            dropped.__cause__ = error
            return dropped
        return error

    async def _read(self, relay: Relay) -> bool:
        """Act on the relay's frames until it ends; ``False`` where the engine was shut down."""
        carried = shut_down = False
        while (frame := await relay.read(self._fetch)) is not None:
            self._require_hold()
            # Figures are carried by every relay until their turn's end, and say nothing of the next frame's place.
            carried = carried or not isinstance(frame, FiguresFrame)
            if isinstance(frame, TakenFrame | RewindResultFrame | ShutdownResultFrame):
                self._replied(frame)
                shut_down = shut_down or isinstance(frame, ShutdownResultFrame)
            elif isinstance(frame, FatalFrame):
                self._fatal = frame.message
            else:
                await self._act(frame)
        if shut_down:
            return False
        if relay.end is RelayEnd.KILLED and (
            self._end_is_unreported or not await self._acts.relay_killed(self._runtime, RELAY_KILLED)
        ):
            raise RelayFailedError(ErrorCode.RELAY_KILLED, RELAY_KILLED)
        if relay.end in (RelayEnd.KILLED, RelayEnd.OUTPUT_BOUND) and not carried:
            raise _no_frame_fits()
        return True

    def _replied(self, reply: Reply) -> None:
        self._kept.pop(reply.id, None)
        waiting = self._waiting.get(reply.id)
        if waiting is not None and not waiting.done():
            waiting.set_result(reply)

    async def _act(self, frame: UpFrame) -> None:
        engine = self._engine
        if engine is None:
            raise RuntimeError("a frame of the engine follows no hello")
        if isinstance(frame, EventFrame | TurnDoneFrame | FailFrame):
            if frame.seq > engine.acted_through:
                if isinstance(frame, FailFrame):
                    await self._acts.fail(self._runtime, frame)
                else:
                    await self._acts.act(self._runtime, frame, frame_id(engine.engine_id, frame.seq))
                engine.acted_through = frame.seq
            # The act may return after the hold's end closed what it handed the frame to: the log may not hold it.
            self._require_hold()
            async with self._writing:
                await self._write(write_down_frame(AckFrame(seq=frame.seq)))
        elif isinstance(frame, FiguresFrame):
            await self._acts.act(self._runtime, frame, frame_id(engine.engine_id, frame.seq))
        elif isinstance(frame, AskingFrame):
            asked = frame_id(engine.engine_id, frame.seq)
            engine.answers[asked] = None
            try:
                await self._acts.act(self._runtime, frame, asked)
            except BaseException:
                # An answer given before the failure stands.
                if engine.answers[asked] is None:
                    del engine.answers[asked]
                raise
        else:
            raise ProtocolFault("a frame out of its place", frame.type.encode())


def _log_hold_end(error: BaseException) -> None:
    logger.info("the engine's relay ended with the session's hold: %s", error)


def _log_failed_beside(error: BaseException, message: str, *args: object) -> None:
    """Log the failure of an act beside the reading that ends no relays; a ``HoldEnded`` is the hold's end."""
    if isinstance(error, HoldEnded):
        _log_hold_end(error)
    else:
        logger.error(message, *args, exc_info=error)


def _relays_end(error: BaseException) -> BaseException:
    """The end of the relays an error of the reading or of an act is: a fault of the protocol is the kind's own."""
    if isinstance(error, ProtocolFault):
        return RelayFailedError(ErrorCode.ENGINE_PROTOCOL, str(error))
    return error


def _frame_data(frame: DownFrame) -> bytes:
    try:
        return write_down_frame(frame)
    except (ValueError, TypeError, RecursionError) as error:
        raise UnsendableFrameError(str(error)) from error


def _no_relay(cause: str) -> ProtocolFault:
    # Whether an engine lives is not known, and a relay started again at once would fail the same way.
    return ProtocolFault("the relay failed before the engine's hello", cause.encode())


def _no_frame_fits() -> ProtocolFault:
    # Every later relay would end at the same place.
    return ProtocolFault(
        f"the relay ends before the engine's next frame; set {OUTPUT_BOUND_VARIABLE} over {ENV_PREFIX}FRAME_MAX_BYTES",
        b"relay_end",
    )
