"""Whether a host process or process group exists, asked of the kernel with a null signal.

A process that exited but is not yet reaped still exists, and so does one another user owns: the kernel
refuses to signal it, which it does only for a target it found.
"""

from __future__ import annotations

import os
from collections.abc import Callable

__all__ = ["process_exists", "process_group_exists"]


def process_exists(pid: int) -> bool:
    """Whether the host process ``pid`` exists.

    No process has a number below one: ``kill`` reads such a number as a set of processes.
    """
    return pid > 0 and _kernel_finds(os.kill, pid)


def process_group_exists(group: int) -> bool:
    """Whether any process of the process group ``group`` exists.

    No group has a number below one: ``killpg`` reads ``0`` as this process's own group.
    """
    return group > 0 and _kernel_finds(os.killpg, group)


def _kernel_finds(send: Callable[[int, int], None], target: int) -> bool:
    """Whether ``send`` with the null signal finds ``target``, whether or not it may signal it."""
    try:
        send(target, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
