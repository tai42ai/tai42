"""The end of an engine's life: the engine ended at a ``shutdown`` frame, and what a life owes its home.

A life owes the redaction of the kept store, where its values were recorded for it, and the removal of the
credential files. Claude Code must have ended before either. One that fails stays owed, and the next
shutdown pays it: a daemon's, or ``settle``'s where no engine is up.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from .credentials import CREDENTIALS_DIRECTORY
from .delivery import Delivery
from .error_codes import ErrorCode
from .protocol import FrameError, ShutdownFrame, ShutdownResultFrame

#: Redacts the kept store where that is owed, and returns why it stays owed, or ``None``.
type RedactOwed = Callable[[], FrameError | None]


class Shutdown:
    """The one shutdown of an engine life, whichever ``shutdown`` frames ask for it."""

    def __init__(
        self,
        *,
        engine_home: Path,
        delivery: Delivery,
        end_sign_in: Callable[[], Awaitable[None]],
        disconnect: Callable[[], Awaitable[None]],
        interrupt_turn: Callable[[], Awaitable[None]],
        redact_owed: RedactOwed,
    ) -> None:
        """Build the shutdown, begun by the first ``take``.

        Args:
            engine_home: The engine's home.
            delivery: The engine life's frames.
            end_sign_in: Ends the sign-in a connect waits on, where there is one: a disconnect waits for that connect.
            disconnect: Disconnects the client and returns once no Claude Code subprocess runs.
            interrupt_turn: Ends the turn that is open, where there is one, and returns once its ``turn_done``
                is sent; called with no subprocess connected.
            redact_owed: Redacts the kept store.
        """
        self._engine_home = engine_home
        self._delivery = delivery
        self._end_sign_in = end_sign_in
        self._disconnect = disconnect
        self._interrupt_turn = interrupt_turn
        self._redact_owed = redact_owed
        # A holder lost while the shutdown runs leaves its frame's id, and the next one sends its own.
        self._ids: list[str] = []
        self._taken = asyncio.Event()

    def take(self, frame: ShutdownFrame) -> None:
        """Begin the shutdown, or have the one that runs answer ``frame`` too."""
        self._ids.append(frame.id)
        self._taken.set()

    async def run(self) -> None:
        """Wait for a ``shutdown`` frame, end the engine and answer; the daemon's life ends with the return.

        What a step handed to this shutdown raises is raised, and no frame is answered.
        """
        await self._taken.wait()
        await self._end_sign_in()
        # Before the turn's end: a running Claude Code could begin another turn after it.
        await self._disconnect()
        # Before it too: a turn the holder opens from here on would never be ended.
        self._delivery.drop_engine_turn()
        await self._interrupt_turn()
        errors = _pay_owed_steps(self._engine_home, self._redact_owed)
        await self._delivery.wait_until_acknowledged()
        for id_ in self._ids:
            self._delivery.reply(
                ShutdownResultFrame(id=id_, errors=errors) if errors else ShutdownResultFrame(id=id_, ok=True)
            )


def settle(engine_home: Path, redact_owed: RedactOwed) -> int:
    """Pay what the last engine life left owed on a home no engine is up on, and return the process's exit status.

    The status is ``0`` where nothing stays owed, and ``1`` with a line on stderr, ``<code> <message>``, for
    each step that failed.
    """
    errors = _pay_owed_steps(engine_home, redact_owed)
    for error in errors:
        sys.stderr.write(f"{error.code} {error.message}\n")
    return 1 if errors else 0


def _pay_owed_steps(engine_home: Path, redact_owed: RedactOwed) -> list[FrameError]:
    """Redact, then remove the credential files whatever came of that; the failures, in that order."""
    try:
        redaction = redact_owed()
    finally:
        removal = _remove_credentials(engine_home)
    return [error for error in (redaction, removal) if error is not None]


def _remove_credentials(engine_home: Path) -> FrameError | None:
    """Remove every credential file that can be removed; the first failure, where there is one."""
    failures: list[FrameError] = []

    def fail(_: object, path: str, error: BaseException) -> None:
        if not isinstance(error, FileNotFoundError):
            message = f"{type(error).__name__}: {error} at {path}"
            failures.append(FrameError(code=ErrorCode.CREDENTIAL_REMOVAL_FAILED, message=message))

    # A path object would be named by its ``repr`` in the failure's text.
    shutil.rmtree(str(engine_home / CREDENTIALS_DIRECTORY), onexc=fail)
    return failures[0] if failures else None
