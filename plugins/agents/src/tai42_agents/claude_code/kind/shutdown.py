"""The engine brought down by the holder, and what its life owes the session's home.

A life owes the redaction of the kept transcript and the removal of the credential files. The engine pays both
as it ends; where none is up, ``settle`` pays what the last one left. What stays undone, or may, is the result's
``failure``, and is never handed to the platform's ``fail``.
"""

from __future__ import annotations

import asyncio
import shlex
from typing import Final
from uuid import uuid4

from tai42_contract.agent_kinds import SessionRuntime, ShutdownResult
from tai42_contract.sandbox import SandboxError, SandboxExecTimeoutError, SessionSandbox

from tai42_agents.claude_code.declaration import engine_home
from tai42_agents.claude_code.engine.codec import ProtocolFault
from tai42_agents.claude_code.engine.commands import Command
from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.placed_values import PLACED_VALUES_FILE
from tai42_agents.claude_code.engine.protocol import ABSENT, FrameError, ShutdownFrame, ShutdownResultFrame
from tai42_agents.claude_code.kind.credentials import credentials_home
from tai42_agents.claude_code.kind.delivery import Delivery, DeliveryEndedError, EngineGoneError
from tai42_agents.claude_code.kind.home import (
    SessionCommandError,
    SessionHome,
    run_engine_command,
    write_engine_code,
)
from tai42_agents.claude_code.kind.life import join_engine
from tai42_agents.claude_code.settings import deployment_settings

_VALUES_STAY: Final = "; the engine's credential values stay on the session's home disk"
_VALUES_MAY_STAY: Final = "; the engine's credential values may stay on the session's home disk"
_TRANSCRIPT_MAY_HOLD_VALUES: Final = "; its kept transcript may hold unredacted values"

#: The text around the cause of each owed step's failure, by its code.
_STEP_FAILURES: Final = {
    ErrorCode.TRANSCRIPT_REDACTION_FAILED.value: ("transcript rewrite failed", _TRANSCRIPT_MAY_HOLD_VALUES),
    ErrorCode.CREDENTIAL_REMOVAL_FAILED.value: ("credential files not removed", _VALUES_STAY),
}


def _read_absent(home: str) -> str:
    """The script printing a word for each thing ``home`` is known not to hold.

    A path that does not test as there is absent only where the nearest folder over it that does can be searched.
    """
    record = shlex.quote(f"{engine_home(home)}/{PLACED_VALUES_FILE}")
    credentials = shlex.quote(credentials_home(home))
    return f"""\
absent() {{
  test ! -e "$1" || return 1
  over=$(dirname "$1")
  test -x "$over" || absent "$over"
}}
if absent {record}; then echo record; fi
if absent {credentials}; then echo credentials
elif files=$(find {credentials} ! -type d) && test -z "$files"; then echo credentials
fi
"""


async def shut_down_engine(rt: SessionRuntime, delivery: Delivery, session_home: SessionHome) -> ShutdownResult:
    """Bring the engine down, or settle what the last one left where none is up."""
    try:
        home = await session_home.read(rt.sandbox, timeout_seconds=deployment_settings().exec_timeout_seconds)
    except (SessionCommandError, SandboxError) as error:
        return ShutdownResult(failure=f"{error}{_unknown(rt.sandbox)}")
    with delivery.end_unreported():
        try:
            failures = await _end_engine(rt, delivery, home)
        finally:
            await delivery.close()
    if failures is None:
        failures = await _settle(rt.sandbox, home)
    return ShutdownResult(failure="; and ".join(failures) or None)


def _unknown(sandbox: SessionSandbox) -> str:
    """What the home may hold where nothing of it is known."""
    return _VALUES_MAY_STAY + (_TRANSCRIPT_MAY_HOLD_VALUES if sandbox.policy.scrub_transcript else "")


async def _end_engine(rt: SessionRuntime, delivery: Delivery, home: str) -> list[str] | None:
    """Have the engine end, and wait for its process's end; the failures, or ``None`` where no engine is up."""
    seconds = deployment_settings().exec_timeout_seconds
    unknown = _unknown(rt.sandbox)
    failures: list[str] = []
    try:
        async with asyncio.timeout(seconds):
            if not delivery.is_open:
                await join_engine(rt, delivery, home)
            reply = await delivery.request(ShutdownFrame(id=uuid4().hex))
            if not isinstance(reply, ShutdownResultFrame):
                raise TypeError(f"a shutdown was answered by {type(reply).__name__}")
            unknown = ""
            failures += [] if reply.errors is ABSENT else [_step_failure(error) for error in reply.errors]
            end = await delivery.wait_end()
            if not isinstance(end, EngineGoneError):
                failures.append(str(end))
    except EngineGoneError:
        return None
    except DeliveryEndedError as ended:
        if isinstance(ended.cause, EngineGoneError):
            return None
        failures.append(f"{ended}{unknown}")
    except ProtocolFault as fault:
        failures.append(f"{fault}{unknown}")
    except TimeoutError:
        failures.append(f"the engine did not exit within {seconds} seconds; it ends with the compute{unknown}")
    return failures


async def _settle(sandbox: SessionSandbox, home: str) -> list[str]:
    """Pay what the last engine left owed on ``home``; the failures."""
    seconds = deployment_settings().exec_timeout_seconds
    try:
        await write_engine_code(sandbox, home, timeout_seconds=seconds)
    except (SessionCommandError, SandboxError) as error:
        return [f"{error}{await _read_owed(sandbox, home, timeout_seconds=seconds)}"]
    try:
        result = await run_engine_command(sandbox, home, Command.SETTLE, timeout_seconds=seconds)
    except SandboxExecTimeoutError:
        cause = f"the engine's shutdown did not end within {seconds} seconds"
    except SandboxError as error:
        cause = str(error)
    else:
        if result.exit_code == 0:
            return []
        if errors := _read_errors(result.stderr):
            return [_step_failure(error) for error in errors]
        cause = f"the engine's shutdown failed ({result.exit_code}): {result.stderr.strip()}"
    return [f"{cause}{await _read_owed(sandbox, home, timeout_seconds=seconds)}"]


def _read_errors(stderr: str) -> list[FrameError]:
    """The steps that failed, each a line ``<code> <message>``; the lines after it that name none are its message's."""
    errors: list[FrameError] = []
    for line in stderr.splitlines():
        code, _, message = line.partition(" ")
        if code in _STEP_FAILURES:
            errors.append(FrameError(code=code, message=message))
        elif errors:
            named = errors.pop()
            errors.append(FrameError(code=named.code, message=f"{named.message}\n{line}"))
    return errors


def _step_failure(error: FrameError) -> str:
    step, left = _STEP_FAILURES.get(error.code, (error.code, ""))
    return f"{step}: {error.message}{left}"


async def _read_owed(sandbox: SessionSandbox, home: str, *, timeout_seconds: float) -> str:
    """What ``home`` may hold of each owed step; what cannot be read may be there."""
    try:
        result = await sandbox.exec(["sh", "-c", _read_absent(home)], timeout_seconds=timeout_seconds)
        absent = result.stdout.split()
    except SandboxError:
        absent = []
    values = "" if "credentials" in absent else _VALUES_MAY_STAY
    return values + ("" if "record" in absent else _TRANSCRIPT_MAY_HOLD_VALUES)


__all__ = ["shut_down_engine"]
