"""Harness self-tests for which processes the respawn-on-exit supervisor watches.

A supervised stack brings back every process a recycle can make exit: each serve worker, the
backend worker, the backend variant's beat and each queue-label worker
(``backend-queue-<label>``), every one a member of the bus census a roll targets. The metrics
server is no recycle target and stays unwatched."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack

from ._unbooted_stack import StandingProcess, UnbootedStack, unbooted_config

pytestmark = pytest.mark.needs("no-stack")


def _stack(names: list[str], *, queue_workers: tuple[str, ...]) -> TaiStack:
    """A bare supervised stack whose processes are ``names`` (no live process behind any)."""
    config = replace(unbooted_config(name="watch", run_backend=True), supervised=True, queue_workers=queue_workers)
    stack = UnbootedStack(config, HarnessSettings(backend="rq"))
    stack.procs = {name: StandingProcess(name, pid) for pid, name in enumerate(names, start=1)}
    return stack


def test_the_supervisor_watches_every_bus_member_process_a_recycle_can_end() -> None:
    names = ["serve", "backend", "backend-queue-b", "backend-beat", "metrics"]
    stack = _stack(names, queue_workers=("b",))
    stack.supervisor.start()
    try:
        with stack.supervisor.lock:
            watched = {name for name in names if stack.supervisor.watches(name)}
    finally:
        stack.supervisor.stop()

    assert watched == {"serve", "backend", "backend-queue-b", "backend-beat"}
