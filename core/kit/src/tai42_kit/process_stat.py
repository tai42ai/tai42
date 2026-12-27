"""The fields of a host process's ``/proc/<pid>/stat``, and the one that tells when the process started."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

__all__ = ["process_stat_fields", "start_ticks"]


def process_stat_fields(pid: int) -> list[str]:
    """The fields of process ``pid``'s ``stat`` after its command name, its state first; none where it is not listed.

    The fields are read past the last ``)``, since the command name may hold any character, and any byte.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):  # reaped before the open, or between the open and the read
        return []
    return stat.rpartition(")")[2].split()


def start_ticks(fields: Sequence[str]) -> int:
    """The clock tick since boot a process started at, from its :func:`process_stat_fields`."""
    return int(fields[19])
