"""A stack's case slot: the one path its routes start, where a test puts the script of its case."""

from __future__ import annotations

import os
from pathlib import Path


def case_slot(storage_root: Path) -> Path:
    """The path a stack's routes start, under the stack's own storage root."""
    return storage_root / "scripted-engine" / "case.py"


def put_case(slot: Path, case_script: Path) -> None:
    """Put ``case_script`` in ``slot``: every start from now on plays it, a running engine keeps its own.

    The slot links to the script, so the script imports what stands beside it.
    """
    if not case_script.is_file():
        raise FileNotFoundError(f"no case script stands at {case_script}")
    slot.parent.mkdir(parents=True, exist_ok=True)
    link = slot.with_suffix(".next")
    link.unlink(missing_ok=True)
    link.symlink_to(case_script.resolve())
    os.replace(link, slot)
