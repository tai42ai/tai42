"""A raise in a step of a park's end: it propagates before the bound; at the bound it is logged and the end goes on."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from tai42_kit.interactions.park_index import DriveInProgressError

__all__ = ["log_raise_and_go_on_at_bound"]


@contextmanager
def log_raise_and_go_on_at_bound(at_bound: bool, log: logging.Logger, message: str, *args: object) -> Iterator[None]:
    """Propagate a raise of the wrapped step, except at the bound, where it is logged as ``message`` % ``args``.

    A live drive's :class:`DriveInProgressError` propagates at the bound too.
    """
    try:
        yield
    except DriveInProgressError:
        raise
    except Exception:
        if not at_bound:
            raise
        log.exception(message, *args)
