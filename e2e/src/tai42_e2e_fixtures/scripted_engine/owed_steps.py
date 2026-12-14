"""What an engine's life owes the home at its end: the transcript's redaction, the credential files' removal."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

from engine.credentials import CREDENTIALS_DIRECTORY
from engine.error_codes import ErrorCode
from engine.placed_values import PLACED_VALUES_FILE
from engine.protocol import FrameError


def pay_owed_steps(home: Path, rewrite_transcript: Callable[[Path], str | None]) -> list[FrameError]:
    """Pay what a life left on the home; one error per step that failed, in the steps' order."""
    errors = []
    unredacted = _redact(home, rewrite_transcript)
    if unredacted is not None:
        errors.append(FrameError(code=ErrorCode.TRANSCRIPT_REDACTION_FAILED, message=unredacted))
    credentials = home / CREDENTIALS_DIRECTORY
    if credentials.exists():
        try:
            # A path object would be named by its ``repr`` in the failure's text.
            shutil.rmtree(str(credentials))
        except OSError as error:
            message = f"{type(error).__name__}: {error} at {error.filename}"
            errors.append(FrameError(code=ErrorCode.CREDENTIAL_REMOVAL_FAILED, message=message))
    return errors


def pay_at_start(home: Path, rewrite_transcript: Callable[[Path], str | None]) -> None:
    """Redact what a life that ended without its shutdown left, or refuse the start."""
    unredacted = _redact(home, rewrite_transcript)
    if unredacted is not None:
        raise StartRefusedError(
            f"the engine cannot start until the kept transcript is redacted: {unredacted};"
            " closing the session removes its disks"
        )


class StartRefusedError(Exception):
    """A start that fails with a text of its own."""


def _redact(home: Path, rewrite_transcript: Callable[[Path], str | None]) -> str | None:
    """Run the rewrite where the placed values say one is owed; what failed, the values then kept."""
    placed_values = home / PLACED_VALUES_FILE
    if not placed_values.exists():
        return None
    unredacted = rewrite_transcript(home)
    if unredacted is None:
        placed_values.unlink()
    return unredacted
