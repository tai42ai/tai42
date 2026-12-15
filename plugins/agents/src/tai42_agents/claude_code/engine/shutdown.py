"""The end of an engine's life: the engine ended at a ``shutdown`` frame, and what a life owes its home.

A life owes the redaction of the kept store, where its values were recorded for it, and the removal of the
credential files. Claude Code must have ended before either: ``settle`` waits for the home's lock for that, which
is held until the daemon's process group has ended, unless the daemon's guard is ended by SIGKILL or a fault it does
not catch: the daemon then keeps the lock until it ends, and the lock is free from there while a process of its
group may still run. A step of the two that fails stays owed, and the next shutdown pays it: a daemon's, or
``settle``'s where no engine is up.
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
from .failure_text import failure_at
from .life import no_engine_on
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
        end_acts: Callable[[], Awaitable[None]],
        disconnect: Callable[[], Awaitable[None]],
        end_turn: Callable[[], Awaitable[None]],
        redact_owed: RedactOwed,
    ) -> None:
        """Build the shutdown, begun by the first ``take``.

        Args:
            engine_home: The engine's home.
            delivery: The engine life's frames.
            end_acts: Ends what the engine runs on its own, a connect among it, and begins no more: a disconnect
                waits for a connect.
            disconnect: Disconnects the client and returns once no Claude Code subprocess runs.
            end_turn: Ends the turn that is open, where there is one, and returns once its ``turn_done``
                is sent; called with no subprocess connected.
            redact_owed: Redacts the kept store.
        """
        self._engine_home = engine_home
        self._delivery = delivery
        self._end_acts = end_acts
        self._disconnect = disconnect
        self._end_turn = end_turn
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
        await self._end_acts()
        # Before the turn's end: a running Claude Code could begin another turn after it.
        await self._disconnect()
        # Before it too: a turn the holder opens from here on would never be ended.
        self._delivery.drop_engine_turn()
        await self._end_turn()
        errors = _pay_owed_steps(self._engine_home, self._redact_owed)
        await self._delivery.wait_until_acknowledged()
        for id_ in self._ids:
            self._delivery.reply(
                ShutdownResultFrame(id=id_, errors=errors) if errors else ShutdownResultFrame(id=id_, ok=True)
            )


def settle(engine_home: Path, redact_owed: RedactOwed) -> int:
    """Pay what the last engine life left owed on a home no engine is up on, and return the process's exit status.

    It pays once the home's lock is free, so once no process of that life runs, unless its guard was ended by
    SIGKILL or a fault it does not catch: the lock is then free at the daemon's end, while a process of its group
    may still run. No daemon starts on the home meanwhile.
    The status is ``0`` where nothing stays owed, and ``1`` with a line on stderr, ``<code> <message>``, for
    each step that failed.
    """
    with no_engine_on(engine_home):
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
            failures.append(FrameError(code=ErrorCode.CREDENTIAL_REMOVAL_FAILED, message=failure_at(error, path)))

    shutil.rmtree(str(engine_home / CREDENTIALS_DIRECTORY), onexc=fail)
    return failures[0] if failures else None
