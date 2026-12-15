"""Run the isolation driver as a test does: bounded, ended whole and failing named at its bound."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from tai42_kit.time_testing import WAIT_TIMEOUT_S

_DRIVER = Path(__file__).with_name("isolated_import_driver.py")


class IsolatedImportDriverOverrunError(Exception):
    """The driver ran past the bound its run was given."""

    def __init__(self, bound_s: float, stderr: str) -> None:
        """Name ``bound_s`` and carry the driver's ``stderr`` up to the kill."""
        super().__init__(
            f"the isolation driver ran past its {bound_s:.0f} s bound and was killed; its stderr:\n{stderr}"
        )


def run_isolated_import_driver(arguments: Sequence[str], *, bound_s: float) -> subprocess.CompletedProcess[str]:
    """Run the driver with ``arguments`` in a fresh isolated interpreter and answer its run.

    The driver runs in a process group of its own, which holds every child it forks. Past
    ``bound_s`` seconds, or when the wait for it raises, the whole group is killed, so no child
    of the driver outlives its run; past the bound :class:`IsolatedImportDriverOverrunError` is
    raised with the driver's stderr.
    """
    command = [sys.executable, "-I", str(_DRIVER), *arguments]
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, process_group=0
    ) as driver:
        try:
            stdout, stderr = driver.communicate(timeout=bound_s)
        except subprocess.TimeoutExpired:
            os.killpg(driver.pid, signal.SIGKILL)
            _, stderr = driver.communicate(timeout=WAIT_TIMEOUT_S)
            raise IsolatedImportDriverOverrunError(bound_s, stderr) from None
        except BaseException:
            os.killpg(driver.pid, signal.SIGKILL)
            raise
    return subprocess.CompletedProcess(command, driver.returncode, stdout, stderr)
