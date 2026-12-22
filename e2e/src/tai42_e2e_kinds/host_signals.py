"""The signals between a test and the scripted engine that pass outside the session's compute.

A script names a host directory the test owns. Where the script holds the event before its ``open_turn``, the engine
marks there that it holds and calls ``open_turn`` once the test lets it there. The engine marks there that its
event's ``open_turn`` asked for its turn, holds the kind call it raised the event in until the test releases it
there, and writes there what each ``open_turn`` call answered. Where the script holds a kind call, the first such call
marks there that it holds and goes on once the test releases it there; a later call, after or beside it, is not held.
A held turn whose hold ended writes there what each act the engine tried after that end raised.
None of it goes through the workspace, so a case that loses or ends the compute in the window still reads and
releases it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import BaseModel, ConfigDict

#: The file the engine writes once it holds its event before the event's ``open_turn``.
HOLDING_FILE = "holding"

#: The file whose creation lets the held event call ``open_turn``.
OPEN_FILE = "open"

#: The file the engine writes once its event's ``open_turn`` asked for its turn and the window under test is open.
ASKED_FILE = "asked"

#: The file whose creation releases the kind call the engine raised its event in.
RELEASE_FILE = "release"

#: The file the engine writes what each of its event's ``open_turn`` calls answered to, in the order they answered.
OPENED_FILE = "opened.json"

#: The file the first held kind call writes its name to once it holds.
HELD_CALL_FILE = "held-call"

#: The file whose creation releases the held kind call.
CALL_RELEASE_FILE = "release-call"

#: The file the engine writes what each act it tried after its turn's hold ended raised to.
AFTER_HOLD_FILE = "after-hold.json"

#: How often a held call looks for the test's signal, in seconds.
RELEASE_POLL_SECONDS = 0.2


class TurnOpened(BaseModel):
    """What one ``open_turn`` call of the event answered: the text it raised, ``None`` where it opened the turn."""

    model_config = ConfigDict(extra="forbid")

    raised: str | None


class TurnsOpened(BaseModel):
    """What each ``open_turn`` call of the event answered, in the order they answered."""

    model_config = ConfigDict(extra="forbid")

    calls: list[TurnOpened]


class ActsAfterHold(BaseModel):
    """What each act the engine tried after its turn's hold ended raised, by the act's name; ``None`` where none."""

    model_config = ConfigDict(extra="forbid")

    raised: dict[str, str | None]


def mark_holding(signal_dir: str) -> None:
    Path(signal_dir, HOLDING_FILE).write_text("holding", encoding="utf-8")


def mark_asked(signal_dir: str) -> None:
    Path(signal_dir, ASKED_FILE).write_text("asked", encoding="utf-8")


def released(signal_dir: str) -> bool:
    return Path(signal_dir, RELEASE_FILE).is_file()


async def wait_for_open(signal_dir: str) -> None:
    """Return once the test let the held event call ``open_turn``."""
    await _wait_for(Path(signal_dir, OPEN_FILE))


async def wait_for_release(signal_dir: str) -> None:
    """Return once the test released the held call."""
    await _wait_for(Path(signal_dir, RELEASE_FILE))


async def _wait_for(signal: Path) -> None:
    while not signal.is_file():
        await asyncio.sleep(RELEASE_POLL_SECONDS)  # noqa: TID251 — the hold under test waits on the test's signal


def write_opened(signal_dir: str, raised: str | None) -> None:
    """Add what one ``open_turn`` call answered after the calls that answered before it."""
    calls = read_opened(signal_dir)
    calls.append(TurnOpened(raised=raised))
    Path(signal_dir, OPENED_FILE).write_text(TurnsOpened(calls=calls).model_dump_json(), encoding="utf-8")


def read_opened(signal_dir: str) -> list[TurnOpened]:
    """What each ``open_turn`` call answered, in order; empty before the first answered."""
    path = Path(signal_dir, OPENED_FILE)
    if not path.is_file():
        return []
    return TurnsOpened.model_validate_json(path.read_text(encoding="utf-8")).calls


def write_after_hold(signal_dir: str, raised: dict[str, str | None]) -> None:
    Path(signal_dir, AFTER_HOLD_FILE).write_text(ActsAfterHold(raised=raised).model_dump_json(), encoding="utf-8")


def read_after_hold(signal_dir: str) -> dict[str, str | None] | None:
    """What each act after the hold's end raised; ``None`` before the engine wrote it."""
    path = Path(signal_dir, AFTER_HOLD_FILE)
    if not path.is_file():
        return None
    return ActsAfterHold.model_validate_json(path.read_text(encoding="utf-8")).raised


async def hold_call(signal_dir: str, call: str) -> None:
    """Hold the kind call ``call`` until the test releases it, where no call held here before it; else return."""
    held = Path(signal_dir, HELD_CALL_FILE)
    if held.is_file():
        return
    held.write_text(call, encoding="utf-8")
    await _wait_for(Path(signal_dir, CALL_RELEASE_FILE))


__all__ = [
    "AFTER_HOLD_FILE",
    "ASKED_FILE",
    "CALL_RELEASE_FILE",
    "HELD_CALL_FILE",
    "HOLDING_FILE",
    "OPENED_FILE",
    "OPEN_FILE",
    "RELEASE_FILE",
    "RELEASE_POLL_SECONDS",
    "ActsAfterHold",
    "TurnOpened",
    "TurnsOpened",
    "hold_call",
    "mark_asked",
    "mark_holding",
    "read_after_hold",
    "read_opened",
    "released",
    "wait_for_open",
    "wait_for_release",
    "write_after_hold",
    "write_opened",
]
