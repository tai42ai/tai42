"""A holder as the kit's start starts one: ``holder_program.py ready``, or ``holder_program.py report <line>``.

``ready`` reports :data:`READY`, then exits at the end of its stdin or, kept by :data:`KEEP`, stands
until it is killed. ``report`` reports ``<line>`` in place of ready and exits.
"""

from __future__ import annotations

import signal
import sys
from pathlib import Path

READY = "ready"
KEEP = "keep"

HOLDER_PROGRAM = Path(__file__)


def main(argv: list[str]) -> int:
    if argv[0] == "report":
        print(argv[1], flush=True)
        return 1
    print(READY, flush=True)
    if sys.stdin.readline() != f"{KEEP}\n":
        return 0
    while True:
        signal.pause()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
