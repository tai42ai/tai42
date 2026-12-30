"""The engine brought up and joined by the holder: ``start`` and ``attach``.

What fails on the kind's own terms is handed to the platform's ``fail``, and the member returns. What else is
raised, the hold's end among it, is the platform's to read.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Final

from pydantic import ValidationError
from tai42_contract.agent_kinds import Acknowledged, EngineState, SessionRuntime
from tai42_contract.sandbox import SandboxError, SandboxExecTimeoutError
from tai42_kit.model_replay_settings import model_replay_settings

from tai42_agents.claude_code.composition import compose_options
from tai42_agents.claude_code.connector import KIND_NAME
from tai42_agents.claude_code.engine.codec import ProtocolFault, write_down_frame
from tai42_agents.claude_code.engine.commands import Command
from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    CLAUDE_AGENT_SDK_VERSION,
    AttachFrame,
    HelloFrame,
    OpenTurn,
    RaisedAsk,
    StartFrame,
)
from tai42_agents.claude_code.kind.delivery import Delivery, EngineGoneError
from tai42_agents.claude_code.kind.home import (
    SessionCommandError,
    SessionHome,
    run_engine_command,
    write_engine_code,
)
from tai42_agents.claude_code.kind.relay import RelaySettings
from tai42_agents.claude_code.settings import deployment_settings
from tai42_agents.claude_code.template import ClaudeCodeKindSettings

logger = logging.getLogger(__name__)

#: What the log holds of an engine life that has no frame in it.
NOTHING_ACKNOWLEDGED: Final = Acknowledged(frame_id=None, turn=None)


class _StartFailedError(Exception):
    """The start failed on the kind's own terms: its code, and its message as text."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def relay_settings() -> RelaySettings:
    """The bounds of a relay, as the deployment's settings now read."""
    settings = deployment_settings()
    return RelaySettings(
        frame_max_bytes=settings.frame_max_bytes,
        exec_output_bytes=settings.exec_output_bytes,
        exec_timeout_seconds=settings.exec_timeout_seconds,
    )


async def join_engine(
    rt: SessionRuntime, delivery: Delivery, home: str, acknowledged: Acknowledged | None = None
) -> HelloFrame:
    """``Delivery.open`` within the deployment's bounds, telling the engine what the log holds of its frames.

    That is ``acknowledged`` where it is given, else read now.
    """
    logged = await rt.acknowledged() if acknowledged is None else acknowledged
    return await delivery.open(_attach_of(logged), relay_settings(), home=home)


def _attach_of(acknowledged: Acknowledged) -> AttachFrame:
    turn = acknowledged.turn
    return AttachFrame(
        acknowledged=acknowledged.frame_id,
        turn=None if turn is None else OpenTurn(turn=turn.turn, frame_id=turn.frame_id),
        asks=[RaisedAsk(frame_id=ask.frame_id, ask_id=ask.ask_id) for ask in acknowledged.asks],
        held=[],
    )


async def start_engine(rt: SessionRuntime, delivery: Delivery, session_home: SessionHome) -> None:
    """Bring the engine up, or join the one that is, and keep a relay to it."""
    if delivery.is_open:
        return
    if refusal := _replay_refusal():
        await rt.fail(ErrorCode.ENGINE_START_FAILED, refusal)
        return
    try:
        home = await _home_to_start_in(rt, session_home)
        _refuse_other_sdk(await _running_engine(rt, delivery, home) or await _new_engine(rt, delivery, home))
    except _StartFailedError as failed:
        await delivery.close()
        await rt.fail(failed.code, str(failed))


async def attach_engine(
    rt: SessionRuntime, delivery: Delivery, session_home: SessionHome, acknowledged: Acknowledged
) -> tuple[EngineState, int | None]:
    """Join the engine a lost holder left, and tell it what the log holds of its frames.

    The engine's state, and the number of a turn it has open that is not the one the log holds open.
    """
    turn = acknowledged.turn
    try:
        home = await _home_to_attach_in(rt, session_home)
        hello = await _in_time(join_engine(rt, delivery, home, acknowledged))
    except EngineGoneError:
        return "gone", None
    except ProtocolFault as fault:
        # The engine may live, so it is not gone; no turn of it can be read, and the failure ends its compute.
        await rt.fail(ErrorCode.ENGINE_PROTOCOL, str(fault))
        return "idle", None
    if refusal := _replay_refusal():
        # The platform runs the failure before any other command, and ends the compute the engine calls its vendor from.
        await delivery.close()
        await rt.fail(ErrorCode.ENGINE_START_FAILED, refusal)
        return "idle", None
    # An engine on another turn than the log's never gives the end of the log's.
    if turn is not None and hello.turn == turn.turn:
        return "mid_turn", None
    return "idle", None if hello.turn is ABSENT else hello.turn


async def rejoin_engine(rt: SessionRuntime, delivery: Delivery, session_home: SessionHome) -> int | None:
    """Keep a relay again to the engine its relays' failure left up, telling it what the log holds.

    The number of the turn it has open.

    Raises ``EngineGoneError`` where no engine is up any more, and ``ProtocolFault`` where none can be joined.
    """
    home = await _home_to_attach_in(rt, session_home)
    hello = await _in_time(join_engine(rt, delivery, home))
    return None if hello.turn is ABSENT else hello.turn


async def _home_to_attach_in(rt: SessionRuntime, session_home: SessionHome) -> str:
    """The session's home; a sandbox that cannot run the read is a ``ProtocolFault``, as at the socket's look."""
    try:
        return await session_home.read(rt.sandbox, timeout_seconds=deployment_settings().exec_timeout_seconds)
    except SandboxError as error:
        raise ProtocolFault("the session's home could not be read", str(error).encode()) from error


async def _in_time(hello: Awaitable[HelloFrame]) -> HelloFrame:
    """The engine's ``hello``; an engine that stays silent is a ``ProtocolFault`` too."""
    seconds = deployment_settings().exec_timeout_seconds
    try:
        async with asyncio.timeout(seconds):
            return await hello
    except TimeoutError:
        raise ProtocolFault("the engine gave no hello", f"nothing within {seconds} seconds".encode()) from None


async def _home_to_start_in(rt: SessionRuntime, session_home: SessionHome) -> str:
    try:
        return await session_home.read(rt.sandbox, timeout_seconds=deployment_settings().exec_timeout_seconds)
    except (SessionCommandError, SandboxError) as error:
        raise _StartFailedError(ErrorCode.ENGINE_START_FAILED, str(error)) from error


async def _running_engine(rt: SessionRuntime, delivery: Delivery, home: str) -> HelloFrame | None:
    """The ``hello`` of the engine that is up, or ``None`` where none answers one."""
    try:
        return await _in_time(join_engine(rt, delivery, home))
    except EngineGoneError:
        return None
    except ProtocolFault as fault:
        # An engine of another protocol ends on the attach it cannot read, and the start takes its place.
        logger.warning("session %s: the engine is started, the one asked gave no hello: %s", rt.session.id, fault)
        return None


async def _new_engine(rt: SessionRuntime, delivery: Delivery, home: str) -> HelloFrame:
    """Write the engine's code under ``home``, start its daemon and join it."""
    seconds = deployment_settings().exec_timeout_seconds
    try:
        await write_engine_code(rt.sandbox, home, timeout_seconds=seconds)
    except (SessionCommandError, SandboxError) as error:
        raise _StartFailedError(ErrorCode.HOME_WRITE_FAILED, str(error)) from error
    stdin = write_down_frame(_start_frame(rt, home))
    try:
        result = await run_engine_command(rt.sandbox, home, Command.START, stdin=stdin, timeout_seconds=seconds)
    except SandboxExecTimeoutError as error:
        message = f"the engine's start did not end within {seconds} seconds"
        raise _StartFailedError(ErrorCode.ENGINE_START_FAILED, message) from error
    except SandboxError as error:
        raise _StartFailedError(ErrorCode.ENGINE_START_FAILED, str(error)) from error
    if result.exit_code != 0:
        # A start the sandbox's system killed wrote nothing.
        message = result.stderr.strip() or f"the engine's start ended ({result.exit_code}) and gave no cause"
        raise _StartFailedError(ErrorCode.ENGINE_START_FAILED, message)
    try:
        return await _in_time(join_engine(rt, delivery, home, NOTHING_ACKNOWLEDGED))
    except EngineGoneError as gone:
        raise _StartFailedError(ErrorCode.ENGINE_START_FAILED, str(gone)) from gone
    except ProtocolFault as fault:
        raise _StartFailedError(ErrorCode.ENGINE_PROTOCOL, str(fault)) from fault


def _replay_refusal() -> str | None:
    """Why no engine is run under the server's model replay; ``None`` where it is off."""
    try:
        mode = model_replay_settings().mode
    except ValidationError as error:
        return f"the MODEL_REPLAY_ settings do not hold: {'; '.join(reason['msg'] for reason in error.errors())}"
    if mode == "off":
        return None
    return (
        f"the {KIND_NAME} kind calls its vendor from inside the session, so its model calls cannot be recorded or "
        f"replayed, and MODEL_REPLAY_MODE is {mode}: run the server with MODEL_REPLAY_MODE=off"
    )


def _start_frame(rt: SessionRuntime, home: str) -> StartFrame:
    settings = deployment_settings()
    asked = ClaudeCodeKindSettings.of_stored(rt.template.kind_settings)
    return StartFrame(
        options=compose_options(asked, rt.template.kind_folders, home=home),
        frame_max_bytes=settings.frame_max_bytes,
        scrub_transcript=rt.sandbox.policy.scrub_transcript,
        log_tail_lines=settings.log_tail_lines,
        lock_wait_interval_seconds=settings.lock_wait_interval_seconds,
        event_result_max_bytes=rt.event_result_max_bytes,
        turn_timeout_seconds=asked.turn_timeout_seconds or settings.turn_timeout_seconds,
        exec_timeout_seconds=settings.exec_timeout_seconds,
        remote_control=rt.session.id if asked.remote_control.enabled else None,
    )


def _refuse_other_sdk(hello: HelloFrame) -> None:
    if hello.sdk_version != CLAUDE_AGENT_SDK_VERSION:
        raise _StartFailedError(
            ErrorCode.ENGINE_VERSION_MISMATCH,
            f"the engine's claude-agent-sdk {hello.sdk_version} is not the kind's pin {CLAUDE_AGENT_SDK_VERSION}: "
            "install the pin where the engine runs",
        )


__all__ = ["NOTHING_ACKNOWLEDGED", "attach_engine", "join_engine", "rejoin_engine", "relay_settings", "start_engine"]
