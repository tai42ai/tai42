"""End the read of a FIFO a test's child waits on."""

from __future__ import annotations

import os
from pathlib import Path


def release_the_reader(fifo: Path) -> None:
    """End the read of ``fifo``.

    Opened for reading and writing, a FIFO opens whether or not a reader holds it; its close is the reader's end.
    """
    os.close(os.open(fifo, os.O_RDWR))
