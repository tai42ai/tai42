"""The ``claude_code`` kind as the platform calls it: its declaration, and each member that works in a session."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

from tai42_contract.agent_kinds import (
    Acknowledged,
    AskOutcome,
    EngineState,
    KindEvent,
    ResolvedInput,
    RewindResult,
    SessionRuntime,
    ShutdownResult,
)
from tai42_contract.sandbox import SandboxError, SessionSandbox
from tai42_contract.sessions import AgentTemplate

from tai42_agents.claude_code.declaration import ClaudeCodeDeclaration
from tai42_agents.claude_code.engine.codec import ProtocolFault
from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import FailFrame, FiguresFrame
from tai42_agents.claude_code.kind.build import build_session
from tai42_agents.claude_code.kind.credentials import place_credentials
from tai42_agents.claude_code.kind.delivery import (
    AskingFrame,
    Delivery,
    DeliveryActs,
    DeliveryEndedError,
    EngineGoneError,
    HoldDroppedError,
    LoggedFrame,
)
from tai42_agents.claude_code.kind.fork import fork_conversation
from tai42_agents.claude_code.kind.hold import Hold
from tai42_agents.claude_code.kind.home import SessionCommandError
from tai42_agents.claude_code.kind.life import attach_engine, rejoin_engine, start_engine
from tai42_agents.claude_code.kind.rewind import rewind_conversation
from tai42_agents.claude_code.kind.shutdown import shut_down_engine

logger = logging.getLogger(__name__)


class ClaudeCodeKind(ClaudeCodeDeclaration):
    """The one object that serves every session of the process.

    What it keeps of a hold is keyed by its runtime and dropped at the hold's end.
    """

    def __init__(self) -> None:
        """Start with no hold."""
        self._acts = DeliveryActs(
            act=self._act,
            fail=_fail,
            engine_gone=self._engine_gone,
            relays_failed=self._end_open_turn_or_fail,
            relay_killed=self._relay_killed,
            act_failed=self._act_failed,
        )
        self._holds: dict[SessionRuntime, Hold] = {}
        self._dropping: set[asyncio.Task[None]] = set()

    def _hold_of(self, rt: SessionRuntime) -> Hold:
        """The hold ``rt`` serves, kept until the hold's end."""
        hold = self._holds.get(rt)
        if hold is None:
            hold = self._holds[rt] = Hold(Delivery(rt, self._acts))
            dropping = asyncio.create_task(self._drop_at_hold_end(rt))
            self._dropping.add(dropping)
            dropping.add_done_callback(self._dropping.discard)
        return hold

    async def _drop_at_hold_end(self, rt: SessionRuntime) -> None:
        await rt.wait_hold_end()
        del self._holds[rt]

    async def build(self, rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        """Write ``template``'s files into the session."""
        await build_session(rt, self._hold_of(rt).session_home, template, previous)

    async def start(self, rt: SessionRuntime) -> None:
        """Bring the engine up, or join the one that is."""
        hold = self._hold_of(rt)
        await start_engine(rt, hold.delivery, hold.session_home)

    async def place_credentials(self, rt: SessionRuntime) -> None:
        """Write the turn's credential files and have the engine read them.

        Returns too where the failure is handed to the platform's ``fail``; what is raised is the platform's to read.
        """
        hold = self._hold_of(rt)
        try:
            if hold.delivery.left_engine_up and not await _rejoin_engine(rt, hold):
                return
            await place_credentials(rt, hold.delivery, hold.session_home)
        except (SessionCommandError, SandboxError) as error:
            await rt.fail(ErrorCode.HOME_WRITE_FAILED, str(error))
        except DeliveryEndedError as ended:
            # Every other end is reported by the acts below: a raise beside it would be a second failure.
            if isinstance(ended.cause, HoldDroppedError):
                raise

    async def attach(self, rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        """Join the engine a lost holder left, and take up the turn the log holds open where the engine runs it.

        Any other turn it runs is stopped: the engine runs one at a time.
        """
        hold = self._hold_of(rt)
        await hold.take_up(rt, acknowledged.turn)
        # A raise ends the hold, and what is kept of it goes with it.
        state, left = await attach_engine(rt, hold.delivery, hold.session_home, acknowledged)
        hold.attached(state, acknowledged.turn)
        if left is not None:
            await hold.stop_left_turn(left)
        return state

    def turn(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        """Run one turn of an input, or go on with the one ``attach`` found running."""
        return self._hold_of(rt).run(rt, turn_input)

    async def answer(self, rt: SessionRuntime, ask_id: str, outcome: AskOutcome) -> None:
        """Hand the engine an ask's end; one its relays' failure left up is joined again first.

        What the engine's open work sends after that failure is read from that join on, not before.
        """
        hold = self._hold_of(rt)
        if hold.delivery.left_engine_up and not await _rejoin_engine(rt, hold):
            return
        await hold.answer(ask_id, outcome)

    async def interrupt(self, rt: SessionRuntime) -> None:
        """End the running turn early."""
        await self._hold_of(rt).interrupt()

    async def fork(self, rt: SessionRuntime, source: SessionSandbox, turn: int | None) -> None:
        """Carry the source session's conversation before ``turn`` into this session."""
        await fork_conversation(rt, self._hold_of(rt).session_home, source, turn)

    async def rewind(self, rt: SessionRuntime, turn: int) -> RewindResult:
        """Take the conversation back to before ``turn``."""
        hold = self._hold_of(rt)
        if hold.delivery.left_engine_up:
            # Where it is not joined, the rewind is refused with the relays' end, the engine's where it was found gone.
            await _rejoin_engine(rt, hold)
        return await rewind_conversation(rt, hold.delivery, hold.session_home, turn)

    async def shutdown(self, rt: SessionRuntime) -> ShutdownResult:
        """Bring the engine down, or settle what the last one left."""
        hold = self._hold_of(rt)
        return await shut_down_engine(rt, hold.delivery, hold.session_home)

    # --- What the engine sends, and the relays' end: inside a turn the turn's, outside one the session's ---

    async def _act(self, rt: SessionRuntime, frame: LoggedFrame | AskingFrame | FiguresFrame, frame_id: str) -> None:
        await self._hold_of(rt).act(rt, frame, frame_id)

    async def _engine_gone(self, rt: SessionRuntime, message: str) -> None:
        try:
            await rt.engine_gone(message)
        finally:
            # The platform writes the end's error; the turn ends after the report, with its usage.
            await self._hold_of(rt).end_open_turn()

    async def _relay_killed(self, rt: SessionRuntime, message: str) -> bool:
        # Inside a turn the next relay carries what this one lost.
        return await self._hold_of(rt).tell_open_turn(ErrorCode.RELAY_KILLED, message)

    async def _act_failed(self, rt: SessionRuntime, error: BaseException) -> None:
        # The engine may live.
        logger.error("session %s: an act on the engine's frames failed", rt.session.id, exc_info=error)
        message = f"the engine's frames are read no further: {str(error) or type(error).__name__}"
        await self._end_open_turn_or_fail(rt, ErrorCode.ENGINE_PROTOCOL, message)

    async def _end_open_turn_or_fail(self, rt: SessionRuntime, code: ErrorCode, message: str) -> None:
        if not await self._hold_of(rt).end_open_turn(code, message):
            await rt.fail(code, message)


async def _rejoin_engine(rt: SessionRuntime, hold: Hold) -> bool:
    """Join the engine again that the relays' failure left up, and stop the turn it runs on: the platform ended it.

    That turn's own calls were answered ended as the turn ended. What the log holds of the engine's frames is
    acknowledged, a call or question still being answered is not presented again, the rest is read from here on.

    Whether the relays are kept up; where they are not, the failure or the engine's end was told to the platform, for
    which the engine is up.
    """
    try:
        running = await rejoin_engine(rt, hold.delivery, hold.session_home)
    except EngineGoneError as gone:
        await rt.engine_gone(str(gone))
        return False
    except ProtocolFault as fault:
        await rt.fail(ErrorCode.ENGINE_PROTOCOL, str(fault))
        return False
    if running is not None:
        await hold.stop_left_turn(running)
    return hold.delivery.is_open


async def _fail(rt: SessionRuntime, frame: FailFrame) -> None:
    await rt.fail(frame.code, frame.message)


__all__ = ["ClaudeCodeKind"]
