"""The fork-safety test helpers: the pool sharing is off for a block alone, an exiting child is
forked and reaped, a module is re-imported fresh, and a daemon thread is started."""

from __future__ import annotations

import sys
import threading

import pytest

from tai42_kit.backend import fork_safety
from tai42_kit.backend.fork_safety_testing import (
    fork_exiting_child,
    reimport_module,
    started_daemon_thread,
    unshared_compute_pool,
)
from tai42_kit.time_testing import poll_until_blocking


def test_unshared_compute_pool_shares_nothing_in_the_block_alone() -> None:
    share = fork_safety.share_compute_pool
    with unshared_compute_pool():
        assert fork_safety.share_compute_pool is not share
        assert fork_safety.share_compute_pool() is None
    assert fork_safety.share_compute_pool is share


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_an_exiting_child_is_forked_and_reaped() -> None:
    fork_exiting_child()


def test_reimport_module_puts_a_fresh_module_in_place() -> None:
    name = "tai42_kit.backend.fork_safety_testing"
    before = sys.modules[name]
    try:
        reimport_module(name)
        assert sys.modules[name] is not before
    finally:
        sys.modules[name] = before


def test_started_daemon_thread_runs_its_target() -> None:
    ran = threading.Event()
    thread = started_daemon_thread(ran.set)
    poll_until_blocking(lambda: not thread.is_alive())
    assert thread.daemon is True
    assert ran.is_set()
