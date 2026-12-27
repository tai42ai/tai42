"""A process's ``/proc/<pid>/stat`` fields, for the tests that check what the scripts read from it."""

from __future__ import annotations

from tai42_kit.process_stat import process_stat_fields, start_ticks
from tai42_kit.time_testing import poll_until_blocking


def stat_flags(pid: int) -> int:
    """The kernel's flags of process ``pid``: the 9th field of its ``stat``."""
    return int(process_stat_fields(pid)[6])


def stat_start_time(pid: int) -> int:
    """The start time of process ``pid``, in clock ticks since boot: the 22nd field of its ``stat``."""
    return start_ticks(process_stat_fields(pid))


def wait_asleep(pid: int) -> None:
    """Return once process ``pid`` sleeps: the state, the 3rd field of its ``stat``, is ``S``."""
    poll_until_blocking(lambda: process_stat_fields(pid)[0] == "S")
