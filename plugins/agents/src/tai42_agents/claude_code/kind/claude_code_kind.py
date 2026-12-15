"""The ``claude_code`` kind as the platform calls it: its declaration, and each member that works in a session."""

from __future__ import annotations

import logging
import weakref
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
from tai42_agents.claude_code.engine.protocol import EngineTurnFrame, FailFrame, FiguresFrame
from tai42_agents.claude_code.kind.build import build_session
from tai42_agents.claude_code.kind.credentials import place_credentials
from tai42_agents.claude_code.kind.delivery import (
    AskingFrame,
    Deliveries,
    DeliveryActs,
    DeliveryEndedError,
    HoldDroppedError,
    LoggedFrame,
)
from tai42_agents.claude_code.kind.home import SessionCommandError
from tai42_agents.claude_code.kind.life import attach_engine, start_engine
from tai42_agents.claude_code.kind.shutdown import shut_down_engine
from tai42_agents.claude_code.kind.turn import HoldTurns

logger = logging.getLogger(__name__)


class ClaudeCodeKind(ClaudeCodeDeclaration):
    """The one object that serves every session of the process; what it keeps of a hold is keyed by its runtime."""

    def __init__(self) -> None:
        """Start with no hold."""
        self._deliveries = Deliveries(
            DeliveryActs(
                act=self._act,
                fail=_fail,
                engine_gone=self._engine_gone,
                protocol_fault=self._protocol_fault,
                relay_killed=self._relay_killed,
                act_failed=self._act_failed,
            )
        )
        self._turns: weakref.WeakKeyDictionary[SessionRuntime, HoldTurns] = weakref.WeakKeyDictionary()

    def _turns_of(self, rt: SessionRuntime) -> HoldTurns:
        """The turns of the hold ``rt`` serves."""
        turns = self._turns.get(rt)
        if turns is None:
            turns = self._turns[rt] = HoldTurns(self._deliveries.of(rt))
        return turns

    async def build(self, rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        """Write ``template``'s files into the session."""
        await build_session(rt, template, previous)

    async def start(self, rt: SessionRuntime) -> None:
        """Bring the engine up, or join the one that is."""
        await start_engine(rt, self._deliveries.of(rt))

    async def place_credentials(self, rt: SessionRuntime) -> None:
        """Write the turn's credential files and have the engine read them.

        Returns too where the failure is handed to the platform's ``fail``; what is raised is the platform's to read.
        """
        try:
            await place_credentials(rt, self._deliveries.of(rt))
        except (SessionCommandError, SandboxError) as error:
            await rt.fail(ErrorCode.HOME_WRITE_FAILED, str(error))
        except DeliveryEndedError as ended:
            # Every other end is reported by the acts below: a raise beside it would be a second failure.
            if isinstance(ended.cause, HoldDroppedError):
                raise

    async def attach(self, rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        """Join the engine a lost holder left; an input's turn it runs is taken up by the next ``turn`` call."""
        turns = self._turns_of(rt)
        open_turn = acknowledged.turn
        # Its frames may be read before the join returns.
        turns.take_up(open_turn.turn if open_turn is not None and open_turn.frame_id is None else None)
        state = await attach_engine(rt, self._deliveries.of(rt), acknowledged)
        if state != "mid_turn":
            turns.take_up(None)
        return state

    def turn(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        """Run one turn of an input, or go on with the one ``attach`` found running."""
        return self._turns_of(rt).run(rt, turn_input)

    async def answer(self, rt: SessionRuntime, ask_id: str, outcome: AskOutcome) -> None:
        """Hand the engine an ask's end."""
        await self._turns_of(rt).answer(ask_id, outcome)

    async def interrupt(self, rt: SessionRuntime) -> None:
        """End the running turn early."""
        await self._turns_of(rt).interrupt()

    async def fork(self, rt: SessionRuntime, source: SessionSandbox, turn: int | None) -> None:
        """Carry the source session's conversation before ``turn`` into this session."""
        raise NotImplementedError

    async def rewind(self, rt: SessionRuntime, turn: int) -> RewindResult:
        """Take the conversation back to before ``turn``."""
        raise NotImplementedError

    async def shutdown(self, rt: SessionRuntime) -> ShutdownResult:
        """Bring the engine down, or settle what the last one left."""
        return await shut_down_engine(rt, self._deliveries.of(rt))

    # --- What the engine sends, and the relays' end: inside a turn the turn's, outside one the session's ---

    async def _act(self, rt: SessionRuntime, frame: LoggedFrame | AskingFrame | FiguresFrame, frame_id: str) -> None:
        if isinstance(frame, EngineTurnFrame):
            raise ProtocolFault("an engine_turn, which this holder does not open", frame.type.encode())
        await self._turns_of(rt).act(rt, frame, frame_id)

    async def _engine_gone(self, rt: SessionRuntime, message: str) -> None:
        try:
            await rt.engine_gone(message)
        finally:
            # The platform writes the end's error; the turn ends after the report, with its usage.
            self._turns_of(rt).end_open_turn()

    async def _protocol_fault(self, rt: SessionRuntime, message: str) -> None:
        if not self._turns_of(rt).end_open_turn(ErrorCode.ENGINE_PROTOCOL, message):
            await rt.fail(ErrorCode.ENGINE_PROTOCOL, message)

    async def _relay_killed(self, rt: SessionRuntime, message: str) -> bool:
        # Inside a turn the next relay carries what this one lost.
        if self._turns_of(rt).tell_open_turn(ErrorCode.RELAY_KILLED, message):
            return True
        await rt.fail(ErrorCode.RELAY_KILLED, message)
        return False

    async def _act_failed(self, rt: SessionRuntime, error: Exception) -> None:
        # The engine may live, and nothing more of it is read.
        logger.error("session %s: an act on the engine's frames failed", rt.session.id, exc_info=error)
        message = f"the engine's frames are read no further: {str(error) or type(error).__name__}"
        if not self._turns_of(rt).end_open_turn(ErrorCode.ENGINE_PROTOCOL, message):
            await rt.fail(ErrorCode.ENGINE_PROTOCOL, message)


async def _fail(rt: SessionRuntime, frame: FailFrame) -> None:
    await rt.fail(frame.code, frame.message)


__all__ = ["ClaudeCodeKind"]
