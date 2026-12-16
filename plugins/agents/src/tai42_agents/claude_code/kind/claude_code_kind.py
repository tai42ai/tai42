"""The ``claude_code`` kind as the platform calls it: its declaration, and each member that works in a session."""

from __future__ import annotations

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
from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import FailFrame, FiguresFrame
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

logger = logging.getLogger(__name__)


class ClaudeCodeKind(ClaudeCodeDeclaration):
    """The one object that serves every session of the process; what it keeps of a hold is keyed by its runtime."""

    def __init__(self) -> None:
        """Start with no hold."""
        self._deliveries = Deliveries(
            DeliveryActs(
                act=_act,
                fail=_fail,
                engine_gone=_engine_gone,
                protocol_fault=_protocol_fault,
                relay_killed=_relay_killed,
                act_failed=_act_failed,
            )
        )

    async def build(self, rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        """Write ``template``'s files into the session, and remove those only the documents of ``previous`` name."""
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
        """Join the engine a lost holder left."""
        return await attach_engine(rt, self._deliveries.of(rt), acknowledged)

    def turn(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        """Run one turn of an input."""
        raise NotImplementedError

    async def answer(self, rt: SessionRuntime, ask_id: str, outcome: AskOutcome) -> None:
        """Hand the engine an ask's end."""
        raise NotImplementedError

    async def interrupt(self, rt: SessionRuntime) -> None:
        """End the running turn early."""
        raise NotImplementedError

    async def fork(self, rt: SessionRuntime, source: SessionSandbox, turn: int | None) -> None:
        """Carry the source session's conversation before ``turn`` into this session."""
        raise NotImplementedError

    async def rewind(self, rt: SessionRuntime, turn: int) -> RewindResult:
        """Take the conversation back to before ``turn``."""
        raise NotImplementedError

    async def shutdown(self, rt: SessionRuntime) -> ShutdownResult:
        """Bring the engine down, or settle what the last one left."""
        return await shut_down_engine(rt, self._deliveries.of(rt))


async def _act(rt: SessionRuntime, frame: LoggedFrame | AskingFrame | FiguresFrame, frame_id: str) -> None:
    raise NotImplementedError


async def _fail(rt: SessionRuntime, frame: FailFrame) -> None:
    await rt.fail(frame.code, frame.message)


async def _engine_gone(rt: SessionRuntime, message: str) -> None:
    await rt.engine_gone(message)


async def _protocol_fault(rt: SessionRuntime, message: str) -> None:
    await rt.fail(ErrorCode.ENGINE_PROTOCOL, message)


async def _relay_killed(rt: SessionRuntime, message: str) -> bool:
    await rt.fail(ErrorCode.RELAY_KILLED, message)
    return False


async def _act_failed(rt: SessionRuntime, error: Exception) -> None:
    # The engine may live, and nothing more of it is read.
    logger.error("session %s: an act on the engine's frames failed", rt.session.id, exc_info=error)
    cause = str(error) or type(error).__name__
    await rt.fail(ErrorCode.ENGINE_PROTOCOL, f"the engine's frames are read no further: {cause}")


__all__ = ["ClaudeCodeKind"]
