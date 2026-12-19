"""The engine brought up and joined by the holder: ``start`` and ``attach``.

What fails on the kind's own terms is handed to the platform's ``fail``, and the member returns. What else is
raised, the hold's end among it, is the platform's to read.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
from collections.abc import Awaitable
from typing import Final

from pydantic import ValidationError
from tai42_contract.agent_kinds import Acknowledged, EngineState, SessionRuntime
from tai42_contract.sandbox import SandboxError, SandboxExecTimeoutError
from tai42_kit.model_replay_settings import model_replay_settings

from tai42_agents.claude_code.composition import compose_options
from tai42_agents.claude_code.connector import KIND_NAME
from tai42_agents.claude_code.declaration import engine_home
from tai42_agents.claude_code.engine.codec import ProtocolFault, write_down_frame
from tai42_agents.claude_code.engine.commands import Command
from tai42_agents.claude_code.engine.engine_socket import SOCKET_NAME
from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import (
    CLAUDE_AGENT_SDK_VERSION,
    AttachFrame,
    HelloFrame,
    OpenTurn,
    RaisedAsk,
    StartFrame,
)
from tai42_agents.claude_code.kind.delivery import ENGINE_ENDED, Delivery, EngineGoneError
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

#: The ``attach`` to an engine the log holds nothing of, or that this hold has already told what the log holds.
NOTHING_ACKNOWLEDGED: Final = AttachFrame(acknowledged=None, turn=None, asks=[], held=[])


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
    rt: SessionRuntime, delivery: Delivery, home: str, attach: AttachFrame = NOTHING_ACKNOWLEDGED
) -> HelloFrame:
    """``Delivery.open`` to an engine that may never have been: with no socket on ``home``, it raises as a refused join.

    The relay is a command of the engine's code, which only a start or a settle writes: on a home that has none the
    relay fails, and would tell nothing of the engine.
    """
    try:
        looked = await rt.sandbox.exec(
            ["sh", "-c", f"test -S {shlex.quote(f'{engine_home(home)}/{SOCKET_NAME}')}"],
            timeout_seconds=deployment_settings().exec_timeout_seconds,
        )
    except SandboxError as error:
        raise ProtocolFault("the engine's socket could not be looked for", str(error).encode()) from error
    if looked.exit_code == 1:
        raise EngineGoneError(ENGINE_ENDED)
    return await delivery.open(attach, relay_settings(), home=home)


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
) -> EngineState:
    """Join the engine a lost holder left, and tell it what the log holds of its frames."""
    turn = acknowledged.turn
    attach = AttachFrame(
        acknowledged=acknowledged.frame_id,
        turn=None if turn is None else OpenTurn(turn=turn.turn, frame_id=turn.frame_id),
        asks=[RaisedAsk(frame_id=ask.frame_id, ask_id=ask.ask_id) for ask in acknowledged.asks],
        held=[],
    )
    try:
        home = await _home_to_attach_in(rt, session_home)
        hello = await _in_time(join_engine(rt, delivery, home, attach))
    except EngineGoneError:
        return "gone"
    except ProtocolFault as fault:
        # The engine may live, so it is not gone; no turn of it can be read, and the failure ends its compute.
        await rt.fail(ErrorCode.ENGINE_PROTOCOL, str(fault))
        return "idle"
    if refusal := _replay_refusal():
        # The platform runs the failure before any other command, and ends the compute the engine calls its vendor from.
        await delivery.close()
        await rt.fail(ErrorCode.ENGINE_START_FAILED, refusal)
        return "idle"
    # An engine on another turn than the log's never gives the end of the log's.
    return "mid_turn" if turn is not None and hello.turn == turn.turn else "idle"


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
        return await _in_time(delivery.open(NOTHING_ACKNOWLEDGED, relay_settings(), home=home))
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
        turn_timeout_seconds=settings.turn_timeout_seconds,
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


__all__ = ["NOTHING_ACKNOWLEDGED", "attach_engine", "join_engine", "relay_settings", "start_engine"]
