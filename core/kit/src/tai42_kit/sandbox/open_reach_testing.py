"""A reach in force with no allow-list and no engine host, as a deployment with neither builds it."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

from tai42_kit.sandbox.network import ReachPolicy
from tai42_kit.sandbox.reach_in_force import put_reach_in_force

__all__ = ["open_reach_in_force"]


@contextlib.contextmanager
def open_reach_in_force() -> Iterator[None]:
    """Hold the reach with no allow-list, no engine host and no unread kind in force for the block, then none."""
    put_reach_in_force(ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=()))
    try:
        yield
    finally:
        put_reach_in_force(None)
