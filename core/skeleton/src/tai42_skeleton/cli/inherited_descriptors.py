"""The descriptors a served worker was started with, kept from the processes the worker starts."""

from __future__ import annotations

import errno
import os


def keep_descriptors_from_children() -> None:
    """Keep every open descriptor but stdin, stdout and stderr out of the programs this process starts.

    A supervised worker gets its listening socket and ``multiprocessing``'s pipes inheritable, and
    uvloop closes none at a child's start: the child would keep the port taken and the supervisor
    from exiting. ``pass_fds`` still hands a child the descriptors it names.
    """
    for name in os.listdir("/dev/fd"):
        descriptor = int(name)
        if descriptor <= 2:
            continue
        try:
            os.set_inheritable(descriptor, False)
        except OSError as exc:
            # Closed since the listing, as the listing's own always is.
            if exc.errno != errno.EBADF:
                raise
