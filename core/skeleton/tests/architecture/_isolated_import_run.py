"""Run the isolation driver as a test does: bounded, ended whole and failing named at its bound."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import FrameType, TracebackType

from tai42_kit.time_testing import WAIT_TIMEOUT_S

_DRIVER = Path(__file__).with_name("isolated_import_driver.py")


class IsolatedImportDriverOverrunError(Exception):
    """The driver ran past the bound its run was given."""

    def __init__(self, bound_s: float, stderr: str) -> None:
        """Name ``bound_s`` and carry the driver's ``stderr`` up to the kill."""
        super().__init__(
            f"the isolation driver ran past its {bound_s:.0f} s bound and was killed; its stderr:\n{stderr}"
        )


def _kill_process_group(pgid: int) -> None:
    # A group with no process left is the state the kill is for.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)


class _SigtermEndsDriverGroup:
    """While entered, SIGTERM kills the driver's process group first, then takes its previous course.

    A SIGTERM before the driver's group is known is held until it is, or until the block is left.
    """

    def __init__(self) -> None:
        self._previous = signal.getsignal(signal.SIGTERM)
        self._driver_pgid: int | None = None
        self._held = False

    def __enter__(self) -> _SigtermEndsDriverGroup:
        signal.signal(signal.SIGTERM, self._on_sigterm)
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        signal.signal(signal.SIGTERM, self._previous)
        if self._held:
            signal.raise_signal(signal.SIGTERM)

    def started(self, driver_pgid: int) -> None:
        """Record the driver's process group, ending it now for a SIGTERM held until it was known."""
        self._driver_pgid = driver_pgid
        if self._held:
            self._end(driver_pgid)

    def _on_sigterm(self, signum: int, frame: FrameType | None) -> None:
        if self._driver_pgid is None:
            self._held = True
        else:
            self._end(self._driver_pgid)

    def _end(self, driver_pgid: int) -> None:
        _kill_process_group(driver_pgid)
        self._held = False
        signal.signal(signal.SIGTERM, self._previous)
        signal.raise_signal(signal.SIGTERM)


def run_isolated_import_driver(arguments: Sequence[str], *, bound_s: float) -> subprocess.CompletedProcess[str]:
    """Run the driver with ``arguments`` in a fresh isolated interpreter and answer its run.

    The driver runs in a process group of its own, which holds every child it forks. Past
    ``bound_s`` seconds, when the wait for it raises, or on a SIGTERM to this process, the whole
    group is killed, so no child of the driver outlives its run; past the bound
    :class:`IsolatedImportDriverOverrunError` is raised with the driver's stderr. Called from the
    main thread only, where a signal handler can be set.
    """
    command = [sys.executable, "-I", str(_DRIVER), *arguments]
    with (
        _SigtermEndsDriverGroup() as sigterm,
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, process_group=0) as driver,
    ):
        sigterm.started(driver.pid)
        try:
            stdout, stderr = driver.communicate(timeout=bound_s)
        except subprocess.TimeoutExpired:
            _kill_process_group(driver.pid)
            _, stderr = driver.communicate(timeout=WAIT_TIMEOUT_S)
            raise IsolatedImportDriverOverrunError(bound_s, stderr) from None
        except BaseException:
            _kill_process_group(driver.pid)
            raise
    return subprocess.CompletedProcess(command, driver.returncode, stdout, stderr)
