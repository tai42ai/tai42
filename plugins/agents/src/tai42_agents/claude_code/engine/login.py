"""The Claude sign-in kept on the session's home: its state, the sign-in itself, and the record that it failed.

The binary owns the stored login; what is known of it here is what ``claude auth`` prints. The code of a
sign-in goes to the process's stdin alone, and the address to the person's question alone: neither is logged.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from typing import Final, cast, override

from .asks import QUESTION_EXPIRED
from .env_prefix import ENV_PREFIX
from .protocol import AnswerFrame

#: The file of the engine's home that stands while the stored login is known to have failed.
LOGIN_FAILED_FILE: Final = "login-failed"

SIGNIN_QUESTION: Final = (
    "Sign in to Claude for this session. Open {address} in your browser, sign in with your Claude subscription, "
    "and paste here the code the page shows. The code is used once; the sign-in stays on this session's private "
    "disk and the platform never reads it."
)
SIGNIN_ANSWER_FORMAT: Final = "text"

NO_ADDRESS: Final = f"the sign-in process printed no address within {ENV_PREFIX}EXEC_TIMEOUT_SECONDS ({{timeout}})"
SIGNIN_ENDED: Final = "the sign-in process ended ({exit})"
SIGNIN_DID_NOT_END: Final = f"the sign-in process did not end within {ENV_PREFIX}EXEC_TIMEOUT_SECONDS ({{timeout}})"
ENDED_BEFORE_CODE: Final = "the sign-in process ended before the code arrived ({exit})"
SIGNIN_WITHDRAWN: Final = "the sign-in was withdrawn ({cause})"
STATUS_DID_NOT_END: Final = f"the sign-in status read did not end within {ENV_PREFIX}EXEC_TIMEOUT_SECONDS ({{timeout}})"
STATUS_UNREADABLE: Final = "the sign-in status read printed no readable status ({exit})"

#: A terminal hyperlink's escapes, each ended by BEL or by ``ESC \``.
OSC8: Final = re.compile("\x1b\\]8;;[^\x07\x1b]*(?:\x07|\x1b\\\\)")

_READ_BYTES: Final = 65536

#: How long the stderr of an ended process is still read, where a process it started holds it open.
_STDERR_DRAIN_SECONDS: Final = 1.0

#: Puts a question, with its answer format, to the session's person and returns its outcome.
Ask = Callable[[str, str], Awaitable[AnswerFrame]]


class LoginState(StrEnum):
    """The stored login, as a connect finds it."""

    PRESENT = "present"
    ABSENT = "absent"
    EXPIRED = "expired"
    FAILED = "failed"


class LoginReadError(Exception):
    """The login's state could not be read; the message is the text a person reads."""


class SignInError(Exception):
    """The sign-in did not complete; the message is the text a person reads."""


def failure_message(cause: str, stderr_tail: str) -> str:
    """``cause``, followed by the process's last stderr lines where they say anything."""
    return f"{cause}: {stderr_tail}" if stderr_tail.strip() else cause


def mark_login_failed(engine_home: Path) -> None:
    """Record that the binary refused the stored login."""
    (engine_home / LOGIN_FAILED_FILE).touch()


def clear_login_failed(engine_home: Path) -> None:
    """Remove the record of a failed login, where one stands."""
    (engine_home / LOGIN_FAILED_FILE).unlink(missing_ok=True)


def login_failed_stands(engine_home: Path) -> bool:
    """Whether the stored login is recorded as failed."""
    return (engine_home / LOGIN_FAILED_FILE).exists()


def address_from_output(lines: Sequence[str]) -> str | None:
    """The sign-in address: the line after the one ending ``visit:``, without its hyperlink escapes."""
    for line, following in pairwise(lines):
        if line.strip().endswith("visit:"):
            address = OSC8.sub("", following).strip()
            return address if address.startswith("https://") else None
    return None


class _AuthProcess(asyncio.SubprocessProtocol):
    """A ``claude auth`` command running under the home, the last lines of its stderr kept as they come.

    Its exit is ``process_exited``'s and not ``asyncio.subprocess.Process.wait``'s, which also waits for the
    pipes: a browser opener the command leaves behind holds them open.
    """

    def __init__(self, log_tail_lines: int) -> None:
        self.stdout = asyncio.StreamReader()
        self._log_tail_lines = log_tail_lines
        self._stderr = b""
        self._stderr_closed = asyncio.Event()
        self._exited = asyncio.Event()

    @classmethod
    async def start(cls, binary: str, *arguments: str, log_tail_lines: int) -> _AuthProcess:
        _, process = await asyncio.get_running_loop().subprocess_exec(
            lambda: cls(log_tail_lines), binary, "auth", *arguments, cwd=Path.home()
        )
        return process

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = cast(asyncio.SubprocessTransport, transport)

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if fd == 1:
            self.stdout.feed_data(data)
        else:
            lines = (self._stderr + data).splitlines(keepends=True)
            self._stderr = b"".join(lines[-self._log_tail_lines :])

    @override
    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        if fd == 1:
            self.stdout.feed_eof()
        elif fd == 2:
            self._stderr_closed.set()

    def process_exited(self) -> None:
        self._exited.set()

    @property
    def exit_code(self) -> int | None:
        """The exit code, ``None`` while the process runs."""
        return self._transport.get_returncode()

    async def wait(self) -> int:
        """Wait for the process's exit and return its code."""
        await self._exited.wait()
        return cast(int, self.exit_code)

    def write_line(self, text: str) -> bool:
        """Write a line to stdin; ``False`` where the process no longer reads it."""
        stdin = cast(asyncio.WriteTransport, self._transport.get_pipe_transport(0))
        if stdin.is_closing():
            return False
        stdin.write(f"{text}\n".encode())
        return True

    async def end(self) -> None:
        """End the process where it still runs, and read what is left of its stderr."""
        if self.exit_code is None:
            # An exit the loop has not heard of yet leaves nothing to kill.
            with suppress(ProcessLookupError):
                self._transport.kill()
            await self._exited.wait()
        # What was read by the bound is the tail: the process itself writes no more.
        with suppress(TimeoutError):
            await asyncio.wait_for(self._stderr_closed.wait(), _STDERR_DRAIN_SECONDS)
        self._transport.close()

    async def failure(self, cause: str) -> str:
        """End the process and return ``cause`` with its stderr's tail."""
        await self.end()
        return failure_message(cause, self._stderr.decode(errors="replace").rstrip("\r\n"))


async def read_login_state(engine_home: Path, binary: str, timeout_seconds: float, log_tail_lines: int) -> LoginState:
    """Read the stored login's state: the failure record first, then what the binary's status command prints.

    Raises:
        LoginReadError: The status command did not end in time, or printed no readable status.
    """
    if login_failed_stands(engine_home):
        return LoginState.FAILED
    status = await _AuthProcess.start(binary, "status", "--json", log_tail_lines=log_tail_lines)
    try:
        try:
            async with asyncio.timeout(timeout_seconds):
                printed = await status.stdout.read()
                exit_code = await status.wait()
        except TimeoutError as error:
            raise LoginReadError(await status.failure(STATUS_DID_NOT_END.format(timeout=timeout_seconds))) from error
        try:
            # The exit code only repeats ``loggedIn``: 1 is logged out, not a failed read.
            return _state_from_status(printed)
        except (ValueError, TypeError, RecursionError) as error:
            raise LoginReadError(await status.failure(STATUS_UNREADABLE.format(exit=exit_code))) from error
    finally:
        await status.end()


def _state_from_status(printed: bytes) -> LoginState:
    status = json.loads(printed)
    if not isinstance(status, dict) or "loginExpiresAt" not in status:
        raise ValueError("no status object")
    logged_in, expires_at = status.get("loggedIn"), status["loginExpiresAt"]
    if not isinstance(logged_in, bool) or not isinstance(expires_at, str | None):
        raise TypeError("a status member of another type")
    expiry = None if expires_at is None else datetime.fromisoformat(expires_at)
    if not logged_in:
        return LoginState.ABSENT
    if expiry is None:
        return LoginState.PRESENT
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    return LoginState.EXPIRED if expiry < datetime.now(UTC) else LoginState.PRESENT


async def sign_in(engine_home: Path, binary: str, ask: Ask, timeout_seconds: float, log_tail_lines: int) -> None:
    """Sign in once: the address the binary prints is asked about, and the person's code is handed to it.

    The process is ended however this returns, a cancellation included. An exit ``0`` clears the failure record.

    Raises:
        SignInError: The sign-in did not complete.
    """
    login = await _AuthProcess.start(binary, "login", "--claudeai", log_tail_lines=log_tail_lines)
    try:
        address = await _read_address(login, timeout_seconds)
        outcome = await ask(SIGNIN_QUESTION.format(address=address), SIGNIN_ANSWER_FORMAT)
        await _finish(login, outcome, timeout_seconds)
    finally:
        await login.end()
        if login.exit_code == 0:
            clear_login_failed(engine_home)


async def _read_address(login: _AuthProcess, timeout_seconds: float) -> str:
    printed = b""
    try:
        async with asyncio.timeout(timeout_seconds):
            while chunk := await login.stdout.read(_READ_BYTES):
                printed += chunk
                whole_lines = printed[: printed.rfind(b"\n") + 1].decode(errors="replace").splitlines()
                address = address_from_output(whole_lines)
                if address is not None:
                    return address
            exit_code = await login.wait()
    except TimeoutError as error:
        raise SignInError(await login.failure(NO_ADDRESS.format(timeout=timeout_seconds))) from error
    raise SignInError(await login.failure(SIGNIN_ENDED.format(exit=exit_code)))


async def _finish(login: _AuthProcess, outcome: AnswerFrame, timeout_seconds: float) -> None:
    """Hand the answer to the process and wait for its exit, or raise for what ended the sign-in first."""
    if login.exit_code is not None:
        raise SignInError(await login.failure(ENDED_BEFORE_CODE.format(exit=login.exit_code)))
    if outcome.outcome == "expired":
        raise SignInError(QUESTION_EXPIRED)
    if outcome.outcome == "withdrawn":
        raise SignInError(SIGNIN_WITHDRAWN.format(cause=outcome.cause))
    try:
        async with asyncio.timeout(timeout_seconds):
            code_taken = login.write_line(str(outcome.answer))
            exit_code = await login.wait()
    except TimeoutError as error:
        raise SignInError(await login.failure(SIGNIN_DID_NOT_END.format(timeout=timeout_seconds))) from error
    if not code_taken:
        raise SignInError(await login.failure(ENDED_BEFORE_CODE.format(exit=exit_code)))
    if exit_code != 0:
        raise SignInError(await login.failure(SIGNIN_ENDED.format(exit=exit_code)))
