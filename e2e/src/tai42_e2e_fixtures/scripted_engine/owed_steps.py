"""The transcript's redaction as a case scripts it, where the engine's own shutdown and start pay it."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from engine.error_codes import ErrorCode
from engine.placed_values import PLACED_VALUES_FILE
from engine.protocol import FrameError
from engine.shutdown import RedactOwed


def scripted_redaction(home: Path, rewrite_transcript: Callable[[Path], str | None]) -> RedactOwed:
    """The redaction the engine's shutdown pays: the case's rewrite, run where the placed values say one is owed.

    The record of the values goes once the rewrite succeeded, and stays where it failed.
    """

    def redact_owed() -> FrameError | None:
        placed_values = home / PLACED_VALUES_FILE
        if not placed_values.exists():
            return None
        unredacted = rewrite_transcript(home)
        if unredacted is not None:
            return FrameError(code=ErrorCode.TRANSCRIPT_REDACTION_FAILED, message=unredacted)
        placed_values.unlink()
        return None

    return redact_owed
