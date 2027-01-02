"""A creator of a holder of :mod:`holder_program`: ``holder_creator.py keep``, or ``holder_creator.py wait``, run as a
script beside it.

It starts the holder through the kit's start and prints the holder's pid. ``keep`` then keeps the
holder and exits; ``wait`` stands, the holder not kept, until it is killed.
"""

from __future__ import annotations

import asyncio
import signal
import sys

from holder_program import (  # pyright: ignore[reportMissingImports] - a script finds its own folder's modules
    HOLDER_PROGRAM,
    KEEP,
    READY,
)

from tai42_kit.sandbox import start_holder


async def main(how: str) -> None:
    started = await start_holder(
        [sys.executable, str(HOLDER_PROGRAM), "ready"],
        env={},
        holder_pid=lambda pid: pid,
        name="the test holder",
        ready_line=READY,
        keep_line=KEEP,
    )
    print(started.pid, flush=True)
    if how == "keep":
        started.keep()
        return
    while True:
        signal.pause()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
