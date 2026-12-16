"""A ``claude_code`` engine's home as a case reads and changes it: whether an engine lives on it, what a life that
ended can leave on it, and what keeps the next shutdown from paying it.

Each way a step is kept from its end is the home's own state, so it meets whatever user the engine runs as.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from tai42_e2e.engine_code import conversation_files, credentials, life, placed_values, redaction


def engine_lives(home: Path) -> bool:
    """Whether a process holds the engine's lock on ``home``; none does where no start ever made the lock."""
    try:
        lock = (home / life.LOCK_NAME).open("rb")
    except FileNotFoundError:
        return False
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


#: The value that was placed, as the kept transcript holds it.
PLACED_VALUE: Final = "acme-placed-value"


def leave_credentials(home: Path) -> None:
    """Leave a credential file."""
    folder = home / credentials.CREDENTIALS_DIRECTORY
    folder.mkdir()
    (folder / "ANTHROPIC_API_KEY").write_text(PLACED_VALUE, encoding="utf-8")


def leave_irremovable_credentials(home: Path) -> None:
    """Leave a file in the place of the credentials' directory, which no removal of a directory removes."""
    (home / credentials.CREDENTIALS_DIRECTORY).write_text(PLACED_VALUE, encoding="utf-8")


def leave_placed_values(home: Path) -> None:
    """Leave the record that says a redaction is owed."""
    redaction.record_placed_values(home, {"ANTHROPIC_API_KEY": PLACED_VALUE})


def kept_transcript(home: Path) -> Path:
    """The transcript Claude Code keeps beside the engine's ``home``, its folder made."""
    # The engine's own home is the working directory, whose parent a relative path does not name.
    transcript = (
        conversation_files.projects_directory(home.absolute().parent / conversation_files.CLAUDE_CODE_DIRECTORY)
        / "kept.jsonl"
    )
    transcript.parent.mkdir(parents=True, exist_ok=True)
    return transcript


def keep_values(home: Path, values: Mapping[str, str], *, redaction_owed: bool) -> Path:
    """Add ``values`` to the kept transcript as one JSON line and, where ``redaction_owed``, to the record of the
    values placed; the transcript."""
    if redaction_owed:
        redaction.record_placed_values(home, values)
    transcript = kept_transcript(home)
    with transcript.open("a", encoding="utf-8") as kept:
        print(json.dumps(dict(values)), file=kept)
    return transcript


def leave_owed_transcript(home: Path) -> Path:
    """Leave a kept transcript that holds the placed value, its redaction owed; the transcript."""
    leave_placed_values(home)
    transcript = kept_transcript(home)
    transcript.write_text(PLACED_VALUE, encoding="utf-8")
    return transcript


def leave_unwritable_transcript(home: Path) -> tuple[Path, Path]:
    """Leave an owed redaction that fails at the kept transcript; the transcript, and the directory whose removal
    lets the redaction write it."""
    transcript = leave_owed_transcript(home)
    # The place the redaction writes the new content to before it takes the transcript's name.
    in_the_way = transcript.with_name(f"{transcript.name}.redacting")
    in_the_way.mkdir()
    return transcript, in_the_way


def leave_endless_placed_values(home: Path) -> None:
    """Leave an owed redaction that never ends: its record is a pipe nobody writes."""
    os.mkfifo(home / placed_values.PLACED_VALUES_FILE)
