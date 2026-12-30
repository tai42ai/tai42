"""The address a worker was given on its command line, in force on every connection of its process."""

from __future__ import annotations

import os
from typing import Any

# The process env outlives a config reload's re-import of a backend's package, and every process the
# worker forks inherits it. The backend's own address setting is left alone: the host reads a change of
# it as a value this process is yet to be respawned for.
WORKER_URL_ENV = "TAI42_BACKEND_WORKER_URL"


def serve_worker_url(url: str) -> None:
    """Make ``url`` the address of every connection of this worker process, across its config reloads."""
    os.environ[WORKER_URL_ENV] = url


def at_worker_url(client_kwargs: dict[str, Any]) -> dict[str, Any]:
    """``client_kwargs``, their ``url`` the one this worker process serves (:func:`serve_worker_url`), if any."""
    url = os.environ.get(WORKER_URL_ENV)
    return {**client_kwargs, "url": url} if url else client_kwargs
