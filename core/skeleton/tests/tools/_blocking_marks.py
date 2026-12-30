"""What the blocking test tools and their test share, kept apart from the tools, which an app imports again."""

from __future__ import annotations

import threading

# How long a body waits for what only a free event loop, or a call beside it, brings.
WAIT_SECONDS = 5

ENTERED = threading.Event()
RELEASED = threading.Event()
TOGETHER = threading.Barrier(4)
