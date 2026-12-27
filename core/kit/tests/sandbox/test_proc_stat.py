"""The readers of a process's ``stat`` the tests share: a process that is gone is refused, never answered for."""

from __future__ import annotations

import subprocess
from collections.abc import Callable

import pytest

from tai42_kit.time_testing import WAIT_TIMEOUT_S

from .proc_stat import stat_flags, stat_start_time, wait_asleep


@pytest.mark.parametrize("read", [stat_flags, stat_start_time, wait_asleep])
def test_a_process_that_is_gone_is_refused_at_once(read: Callable[[int], object]) -> None:
    process = subprocess.Popen(["true"])
    process.wait(WAIT_TIMEOUT_S)

    with pytest.raises(IndexError):
        read(process.pid)
