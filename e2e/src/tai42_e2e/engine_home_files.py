"""A ``claude_code`` engine's home as a case reads and changes it: whether an engine lives on it, the conversation it
goes on with and where Claude Code keeps its transcripts beside it, what a life that ended can leave on it, and what
keeps the next shutdown from paying it.

Each way a step is kept from its end is the home's own state, so it meets whatever user the engine runs as.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import Final

from tai42_e2e.engine_code import (
    conversation_end,
    conversation_files,
    credentials,
    life,
    placed_values,
    redaction,
    rewind_record,
    turn_point,
    turns_ledger,
)
from tai42_e2e.engine_code import transcript as engine_transcript
from tai42_e2e.session_driving import SESSION_DEADLINE
from tai42_e2e.waiting import wait_for


def engine_home_in(session_home: Path) -> Path:
    """The engine's own folder in the session's home ``session_home``."""
    return session_home / ".tai42"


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


def engine_down(home: Path) -> None:
    """Return once no engine runs on ``home``."""
    wait_for(lambda: not engine_lives(home), deadline=SESSION_DEADLINE, message=f"an engine still runs on {home}")


def kept_conversation(home: Path) -> str | None:
    """The id of the conversation the engine of ``home`` goes on with; ``None`` where it has none."""
    stored = home / conversation_files.CONVERSATION_ID_FILE
    return stored.read_text(encoding="utf-8").strip() if stored.exists() else None


def claude_code_projects(home: Path) -> Path:
    """The folder of Claude Code's projects on the home of the engine's ``home``, each project's transcripts in it."""
    return conversation_files.projects_directory(home.parent / conversation_files.CLAUDE_CODE_DIRECTORY)


def transcripts(home: Path) -> list[Path]:
    """Every transcript Claude Code keeps on the home of the engine's ``home``."""
    return sorted(claude_code_projects(home).glob("*/*.jsonl"))


def conversation_transcript(home: Path, conversation_id: str) -> Path:
    """The one transcript of the conversation ``conversation_id`` on the home of the engine's ``home``.

    Raises:
        ValueError: Claude Code keeps no transcript of ``conversation_id`` there, or more than one.
    """
    kept = transcripts(home)
    name = conversation_files.transcript_name(conversation_id)
    found = [path for path in kept if path.name == name]
    if len(found) != 1:
        raise ValueError(
            f"Claude Code keeps {len(found)} transcripts of the conversation {conversation_id} of the engine of "
            f"{home}, not one; its transcripts there: {[str(path) for path in kept]}"
        )
    return found[0]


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


def left_transcript(home: Path) -> Path:
    """Where a case leaves a transcript of its own in Claude Code's projects folder beside the engine's ``home``."""
    # The engine's own home is the working directory, whose parent a relative path does not name.
    return claude_code_projects(home.absolute()) / "kept.jsonl"


def leave_owed_transcript(home: Path) -> Path:
    """Leave at ``left_transcript`` a transcript that holds the placed value, its redaction owed; the transcript."""
    leave_placed_values(home)
    transcript = left_transcript(home)
    transcript.parent.mkdir(parents=True, exist_ok=True)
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


def leave_half_cut(home: Path, turn: int) -> None:
    """Leave, once no engine runs on ``home``, a rewind to before ``turn`` that died between the cut's two writes: the
    act's record with its files' part over, the conversation the engine goes on with cut where the engine cuts it, and
    the turns ledger as it stood, ``turn``'s line among it. The template keeps no checkpoints.

    A case cannot time a kill between those two writes, so the state is made by writing them.

    Raises:
        WaitTimeoutError: an engine still runs on ``home`` at the session's deadline.
        ValueError: the engine of ``home`` goes on with no conversation, or Claude Code keeps no one transcript of
            it.
        NoTurnPointError: the engine would refuse a rewind to before ``turn``.
    """
    engine_down(home)
    conversation_id = kept_conversation(home)
    if conversation_id is None:
        raise ValueError(f"the engine of {home} goes on with no conversation to cut")
    kept = conversation_transcript(home, conversation_id)
    found = turn_point.find_turn_point(
        turn,
        turns_ledger.TurnsLedger(home).read().first_message(turn),
        engine_transcript.parse_transcript(kept.read_bytes()),
    )
    record = rewind_record.RewindRecord(home)
    record.end_files(record.begin(turn, files_restored=False))
    conversation_end.append_cut_record(kept, conversation_id=conversation_id, point=found.point, cut_entry=found.entry)
