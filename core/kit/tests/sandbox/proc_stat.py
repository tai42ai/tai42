"""A process's ``/proc/<pid>/stat`` fields, for the tests that check what the scripts read from it."""

from __future__ import annotations

from pathlib import Path

from tai42_kit.time_testing import poll_until_blocking


def _stat_fields(pid: int) -> list[str]:
    """The fields of process ``pid``'s ``stat`` from the 3rd on, read past its last ``)``.

    The command name before them may hold any character, a ``)`` too.
    """
    return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()


def stat_flags(pid: int) -> int:
    """The kernel's flags of process ``pid``: the 9th field of its ``stat``."""
    return int(_stat_fields(pid)[6])


def stat_start_time(pid: int) -> int:
    """The start time of process ``pid``, in clock ticks since boot: the 22nd field of its ``stat``."""
    return int(_stat_fields(pid)[19])


def wait_asleep(pid: int) -> None:
    """Return once process ``pid`` sleeps: the state, the 3rd field of its ``stat``, is ``S``."""
    poll_until_blocking(lambda: _stat_fields(pid)[0] == "S")
