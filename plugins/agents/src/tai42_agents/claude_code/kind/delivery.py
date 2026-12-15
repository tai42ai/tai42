"""The holder's side of the delivery rule: over any number of relays, no frame is lost and none is acted on twice.

A down frame with an ``id`` is kept until the engine's reply names it, and sent again on each new relay, after the
answer that told the engine of the ask or the turn it names. An up frame is handed to the kind once: each new relay
tells the engine which frames this side has, and an answer no relay took goes on the next. One the engine presents
again, its answer lost with a relay, is answered again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Final

from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.sandbox import SandboxError, SessionSandbox

from tai42_agents.claude_code.engine.codec import ProtocolFault, frame_id, write_down_frame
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
from tai42_agents.claude_code.kind.relay import Relay, RelayEnd, RelaySettings
from tai42_agents.claude_code.settings import ENV_PREFIX

logger = logging.getLogger(__name__)

#: The end of an engine that left no ``fatal``.
ENGINE_ENDED: Final = "the engine's process ended unexpectedly; the next turn starts it again"

RELAY_CLOSED: Final = "the engine's relay was closed"

RELAY_KILLED: Final = (
    f"the relay's output passed the sandbox exec bound; set {ENV_PREFIX}EXEC_OUTPUT_BYTES under "
    "TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES"
)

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

    def __init__(self, cause: Exception) -> None:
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
    started. What it raises ends the relays and is ``act_failed``'s. ``fail`` is the engine's ``fail``, acted on as
    ``act`` is.

    ``engine_gone``, with the cause of an engine's end no ``shutdown`` asked for, ``protocol_fault``, with what was
    read, and ``act_failed`` are called once the relays ended and the waiting members are released. ``relay_killed``
    returns whether the next relay is started. None of these four is called inside ``Delivery.end_unreported``.
    """

    act: Callable[[SessionRuntime, LoggedFrame | AskingFrame | FiguresFrame, str], Awaitable[None]]
    fail: Callable[[SessionRuntime, FailFrame], Awaitable[None]]
    engine_gone: Callable[[SessionRuntime, str], Awaitable[None]]
    protocol_fault: Callable[[SessionRuntime, str], Awaitable[None]]
    relay_killed: Callable[[SessionRuntime, str], Awaitable[bool]]
    act_failed: Callable[[SessionRuntime, Exception], Awaitable[None]]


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
    #: The ``AskingFrame``s acted on, by their id: the answer, or ``None`` while there is none.
    answers: dict[str, Answer | None] = field(default_factory=dict)
    #: The bytes of the answers no relay took yet, by the id of the frame each answers.
    unsent: dict[str, bytes] = field(default_factory=dict)


class Delivery:
    """The frames in flight of one hold, over one relay after another."""

    def __init__(self, runtime: SessionRuntime, acts: DeliveryActs) -> None:
        """Start with no relay and nothing kept."""
        self._loop = asyncio.get_running_loop()
        self._runtime = weakref.ref(runtime, self._release)
        self._acts = acts
        self._kept: dict[str, _Kept] = {}
        self._waiting: dict[str, asyncio.Future[Reply]] = {}
        self._engine: _Engine | None = None
        self._fatal: str | None = None
        # The relay frames are written to: none between two relays, and none until the kept frames are sent again.
        self._relay: Relay | None = None
        self._writing = asyncio.Lock()
        self._reading: asyncio.Task[None] | None = None
        self._ended: asyncio.Future[Exception] | None = None
        self._end_is_unreported = False

    # --- The relays -------------------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        """Whether relays are kept up, each started again where the one before it ended."""
        return self._reading is not None

    async def open(self, attach: AttachFrame, settings: RelaySettings) -> HelloFrame:
        """Join the engine and keep a relay to it until the relays end for good; the engine's ``hello``.

        Raises ``EngineGoneError`` where no engine accepts the join and ``ProtocolFault`` where no ``hello`` can be
        read, the relay's own failure among it; neither is reported through the acts.
        """
        if self.is_open:
            raise RuntimeError("the session's relay is open")
        relay, hello = await self._join(attach, settings)
        self._ended = self._loop.create_future()
        self._reading = asyncio.create_task(self._keep_reading(relay, attach, settings))
        return hello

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

    async def wait_end(self) -> Exception | None:
        """Wait until the relays end for good; the end as ``DeliveryEndedError.cause`` gives it.

        ``None`` where no ``open`` came before.
        """
        return None if self._ended is None else await asyncio.shield(self._ended)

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

    def _release(self, _: object) -> None:
        # A runtime may be collected on any thread.
        if self._reading is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._reading.cancel)

    def _held(self) -> SessionRuntime:
        runtime = self._runtime()
        if runtime is None:
            raise HoldDroppedError("the session's hold ended")
        return runtime

    def _sandbox(self) -> SessionSandbox:
        runtime = self._held()
        try:
            return runtime.sandbox
        except Exception as error:
            raise HoldDroppedError(str(error)) from error

    async def _fetch(self, path: str) -> bytes:
        return await self._sandbox().get_file(path)

    async def _join(self, attach: AttachFrame, settings: RelaySettings) -> tuple[Relay, HelloFrame]:
        """Start relays until one gives the engine's ``hello``, and send the kept frames on it."""
        while True:
            sandbox, expires_at = self._sandbox(), self._held().session.expires_at
            try:
                relay = await Relay.start(sandbox, settings, expires_at=expires_at)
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
            await relay.write(write_down_frame(self._as_it_stands(attach)))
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

    def _as_it_stands(self, attach: AttachFrame) -> AttachFrame:
        """``attach`` with what was done with the engine's frames since: the relay carries none of them again."""
        engine = self._engine
        if engine is None:
            return attach
        acted_through = engine.acted_through
        return replace(
            attach,
            acknowledged=frame_id(engine.engine_id, acted_through) if acted_through else attach.acknowledged,
            held=[asked for asked, answer in engine.answers.items() if answer is None or asked in engine.unsent],
        )

    async def _resume(self, relay: Relay, hello: HelloFrame) -> None:
        if self._engine is None or self._engine.engine_id != hello.engine_id:
            self._forget_engine()
            self._engine = _Engine(hello.engine_id)
        async with self._writing:
            self._relay = relay
            await self._write_unsent()
            for kept in self._kept.values():
                await self._write_kept(kept)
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

    async def post(self, frame: KeptFrame) -> None:
        """Send ``frame``, on the next relay where there is none now, and keep it until the engine took it.

        A ``CredentialsFrame`` takes the place of an earlier one no member waits on.
        """
        data = _frame_data(frame)
        async with self._writing:
            if isinstance(frame, CredentialsFrame):
                self._drop_credentials()
            kept = self._kept[frame.id] = _Kept(frame, data, of_engine=self.is_open)
            await self._write_kept(kept)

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

    async def answer(self, asked: str, answer: Answer) -> None:
        """Give the engine the answer to the frame of the id ``asked``, as ``act`` was given it.

        An answer no relay takes now is kept for the next.

        Raises ``UnsendableFrameError`` with the frame still unanswered: the caller answers with that failure.
        """
        data = _frame_data(answer)
        engine = self._engine
        if engine is None or asked not in engine.answers:
            return  # The engine that asked has ended.
        engine.answers[asked] = answer
        engine.unsent[asked] = data
        async with self._writing:
            await self._write_unsent()

    async def _write_unsent(self) -> None:
        engine = self._engine
        if engine is None:
            return
        for asked, data in list(engine.unsent.items()):
            if not await self._write(data):
                return
            del engine.unsent[asked]
            if not isinstance(engine.answers[asked], AskRaisedFrame | TurnOpenedFrame):
                # Its act runs again where it is presented again: the platform answers a ``call_id`` from its log.
                del engine.answers[asked]

    async def _write_kept(self, kept: _Kept) -> None:
        # The answer that gave the engine the id or the number the frame names may be lost with an earlier relay, and
        # the engine's own frame not presented again yet. One the engine did read changes nothing there. The answers
        # are taken before the first write: an answer given or an ask acted on while it awaits changes them.
        answers = self._engine.answers.values() if self._engine is not None else ()
        for answer in [answer for answer in answers if answer is not None and _names(kept.frame, answer)]:
            await self._write(write_down_frame(answer))
        await self._write(kept.data)

    async def _write(self, data: bytes) -> bool:
        """Write to the relay; whether there is one that took it."""
        if self._relay is None:
            return False
        # A relay that takes no more has ended: the next carries what is kept, and the engine presents again an
        # event whose ``ack`` it did not read.
        with contextlib.suppress(SandboxError):
            await self._relay.write(data)
            return True
        return False

    # --- Up frames --------------------------------------------------------------------------

    async def _keep_reading(self, relay: Relay, attach: AttachFrame, settings: RelaySettings) -> None:
        """Read one relay after another until they end for good, and report that end."""
        try:
            try:
                while await self._read(relay):
                    self._relay = None
                    await relay.close()
                    relay, _ = await self._join(attach, settings)
            finally:
                self._relay = None
                await relay.close()
        except asyncio.CancelledError:
            self._end(HoldDroppedError(RELAY_CLOSED))
            raise
        except ProtocolFault as fault:
            await self._end_and_report(RelayFailedError(ErrorCode.ENGINE_PROTOCOL, str(fault)))
        except Exception as error:
            await self._end_and_report(error)
        else:
            self._forget_engine()
            self._end(EngineGoneError("the engine was shut down", shut_down=True))

    def _end(self, cause: Exception) -> None:
        self._reading = None
        assert self._ended is not None  # noqa: S101 - set at the open this end follows
        self._ended.set_result(cause)
        for reply in self._waiting.values():
            if not reply.done():
                reply.set_exception(DeliveryEndedError(cause))

    async def _end_and_report(self, error: Exception) -> None:
        end = self._hold_end(error)
        self._end(end)
        if self._end_is_unreported:
            return
        runtime = self._runtime()
        if runtime is None or isinstance(end, HoldDroppedError):
            logger.info("the engine's relay ended with the session's hold: %s", error)
            return
        try:
            if isinstance(error, EngineGoneError):
                if not error.shut_down:
                    await self._acts.engine_gone(runtime, str(error))
            elif not isinstance(error, RelayFailedError):
                await self._acts.act_failed(runtime, error)
            elif error.code is ErrorCode.ENGINE_PROTOCOL:
                await self._acts.protocol_fault(runtime, str(error))
            # The kind was told of a killed relay where it chose the end.
        except Exception:
            # The platform refuses a report once the hold ended; the next holder finds the engine's state itself.
            logger.exception("session %s: the end of the engine's relay was not reported", runtime.session.id)

    def _hold_end(self, error: Exception) -> Exception:
        """The hold's end where the hold or its compute is gone, whichever error met it first; ``error`` otherwise."""
        try:
            self._sandbox()
        except HoldDroppedError as dropped:
            return dropped
        return error

    async def _read(self, relay: Relay) -> bool:
        """Act on the relay's frames until it ends; ``False`` where the engine was shut down."""
        carried = shut_down = False
        while (frame := await relay.read(self._fetch)) is not None:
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
            self._end_is_unreported or not await self._acts.relay_killed(self._held(), RELAY_KILLED)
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
        assert engine is not None  # noqa: S101 - set at the hello this frame follows
        if isinstance(frame, EventFrame | TurnDoneFrame | FailFrame):
            if frame.seq > engine.acted_through:
                if isinstance(frame, FailFrame):
                    await self._acts.fail(self._held(), frame)
                else:
                    await self._acts.act(self._held(), frame, frame_id(engine.engine_id, frame.seq))
                engine.acted_through = frame.seq
            await self._acknowledge(AckFrame(seq=frame.seq))
        elif isinstance(frame, FiguresFrame):
            await self._acts.act(self._held(), frame, frame_id(engine.engine_id, frame.seq))
        elif isinstance(frame, AskingFrame):
            asked = frame_id(engine.engine_id, frame.seq)
            if asked not in engine.answers:
                engine.answers[asked] = None
                try:
                    await self._acts.act(self._held(), frame, asked)
                except BaseException:
                    # An answer given before the failure stands.
                    if engine.answers.get(asked) is None:
                        engine.answers.pop(asked, None)
                    raise
            elif (answer := engine.answers[asked]) is not None:
                await self._acknowledge(answer)
        else:
            raise ProtocolFault("a frame out of its place", frame.type.encode())

    async def _acknowledge(self, frame: AckFrame | Answer) -> None:
        async with self._writing:
            await self._write(write_down_frame(frame))


class Deliveries:
    """Each hold's ``Delivery``, kept as long as the platform keeps the hold's runtime."""

    def __init__(self, acts: DeliveryActs) -> None:
        """Take the acts every hold's delivery calls."""
        self._acts = acts
        self._by_runtime: weakref.WeakKeyDictionary[SessionRuntime, Delivery] = weakref.WeakKeyDictionary()

    def of(self, runtime: SessionRuntime) -> Delivery:
        """The delivery of the hold ``runtime`` serves."""
        delivery = self._by_runtime.get(runtime)
        if delivery is None:
            delivery = self._by_runtime[runtime] = Delivery(runtime, self._acts)
        return delivery


def _frame_data(frame: DownFrame) -> bytes:
    try:
        return write_down_frame(frame)
    except (ValueError, TypeError, RecursionError) as error:
        raise UnsendableFrameError(str(error)) from error


def _names(frame: KeptFrame, answer: Answer) -> bool:
    """Whether ``frame`` names what ``answer`` gave the engine: an ask's id, or the number of a turn it began."""
    if isinstance(frame, AnswerFrame):
        return isinstance(answer, AskRaisedFrame) and answer.ask_id == frame.ask_id
    if isinstance(frame, InterruptFrame):
        return isinstance(answer, TurnOpenedFrame) and answer.turn == frame.turn
    return False


def _no_relay(cause: str) -> ProtocolFault:
    # Whether an engine lives is not known, and a relay started again at once would fail the same way.
    return ProtocolFault("the relay failed before the engine's hello", cause.encode())


def _no_frame_fits() -> ProtocolFault:
    # Every later relay would end at the same place.
    return ProtocolFault(
        f"the relay ends before the engine's next frame; set {ENV_PREFIX}EXEC_OUTPUT_BYTES over "
        f"{ENV_PREFIX}FRAME_MAX_BYTES",
        b"relay_end",
    )
