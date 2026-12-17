"""The holder of a fake compute: the process the compute's record names, standing until the compute's end.

It runs as :data:`HOLDER_ARGV`, its environment naming its compute, in a session of its own, so it
outlives the worker that started it. It writes one line to its stdout, :data:`READY`, then reads one
line from its stdin: :data:`KEEP`, after which it stands until it is killed, or the end of it (its
creator stopped), at which it exits. Only the standard library is imported.
"""

from __future__ import annotations

import signal
import sys
from typing import Final

READY: Final = "ready"
KEEP: Final = "keep"

#: The command that runs a holder, under the interpreter of the process that starts it.
HOLDER_ARGV: Final = (sys.executable, "-m", "tai42_e2e_fixtures.sandbox_compute_holder")


def main() -> int:
    """Report, wait to be kept, and stand until killed; return the exit code of a holder not kept."""
    print(READY, flush=True)
    if sys.stdin.readline() != f"{KEEP}\n":
        return 0
    while True:
        signal.pause()


if __name__ == "__main__":
    sys.exit(main())
