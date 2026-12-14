"""An engine that owes the redaction of its transcript at its end, and fails it."""

from __future__ import annotations

from pathlib import Path

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.start import start_engine
from tai42_e2e_fixtures.scripted_engine.wire import placed_values


def owe_redaction(home: Path) -> None:
    (home / placed_values.PLACED_VALUES_FILE).write_text("[]", encoding="utf-8")


async def play(_engine: ScriptedEngine) -> None:
    """Stay up."""


def fail(_home: Path) -> str:
    return "PermissionError: not writable at /home/sandbox/.claude/projects/kept.jsonl"


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play, before_listen=owe_redaction, rewrite_transcript=fail)))
