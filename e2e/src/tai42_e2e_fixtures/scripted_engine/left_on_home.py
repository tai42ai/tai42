"""What an engine's life that ended can leave on its home, and what keeps the next shutdown from paying it.

Each way a step is kept from its end is the home's own state, so it meets whatever user the engine runs as.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from engine.conversation_files import CLAUDE_CODE_DIRECTORY, projects_directory
from engine.credentials import CREDENTIALS_DIRECTORY
from engine.placed_values import PLACED_VALUES_FILE
from engine.redaction import record_placed_values

#: The value that was placed, as the kept transcript holds it.
PLACED_VALUE: Final = "acme-placed-value"


def leave_credentials(home: Path) -> None:
    """Leave a credential file."""
    credentials = home / CREDENTIALS_DIRECTORY
    credentials.mkdir()
    (credentials / "ANTHROPIC_API_KEY").write_text(PLACED_VALUE, encoding="utf-8")


def leave_irremovable_credentials(home: Path) -> None:
    """Leave a file in the place of the credentials' directory, which no removal of a directory removes."""
    (home / CREDENTIALS_DIRECTORY).write_text(PLACED_VALUE, encoding="utf-8")


def leave_placed_values(home: Path) -> None:
    """Leave the record that says a redaction is owed."""
    record_placed_values(home, {"ANTHROPIC_API_KEY": PLACED_VALUE})


def kept_transcript(home: Path) -> Path:
    """The transcript Claude Code keeps beside the engine's ``home``, its folder made."""
    # The engine's own home is the working directory, whose parent a relative path does not name.
    transcript = projects_directory(home.absolute().parent / CLAUDE_CODE_DIRECTORY) / "kept.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    return transcript


def keep_values(home: Path, values: Mapping[str, str], *, redaction_owed: bool) -> Path:
    """Add ``values`` to the kept transcript as one JSON line and, where ``redaction_owed``, to the record of the
    values placed; the transcript."""
    if redaction_owed:
        record_placed_values(home, values)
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
    os.mkfifo(home / PLACED_VALUES_FILE)
