"""A worker's forks and the shared compute pool, held apart per test.

The pool sharing a fork guard starts is process-wide, and each test stands for its own process: it
shares the pool only in a process it forks. The forks and re-imports here are the two sides a
reload-and-fork race test runs against each other.
"""

from __future__ import annotations

import importlib
import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from tai42_kit.backend import fork_safety

__all__ = ["fork_exiting_child", "reimport_module", "started_daemon_thread", "unshared_compute_pool"]


@contextmanager
def unshared_compute_pool() -> Iterator[None]:
    """Keep a fork guard installed in the block from sharing this process's compute pool."""
    kept = fork_safety.share_compute_pool
    fork_safety.share_compute_pool = _share_nothing
    try:
        yield
    finally:
        fork_safety.share_compute_pool = kept


def _share_nothing() -> None:
    return None


def fork_exiting_child() -> None:
    """Fork a child that exits at once, and reap it."""
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os._exit(0)
    os.waitpid(pid, 0)


def reimport_module(name: str) -> None:
    """Drop the module ``name`` and import it again, as a reload does."""
    sys.modules.pop(name, None)
    importlib.import_module(name)


def started_daemon_thread(target: Callable[[], Any]) -> threading.Thread:
    """Run ``target`` on a started daemon thread."""
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread
