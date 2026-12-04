"""The hold a worker keeps on a row of the ownership acts' two tables, the session record's lease shape.

A row is held by the worker whose token its ``holder`` names until its ``lease_until``; a row
whose ``holder`` is NULL or whose ``lease_until`` has passed is lapsed, and the next worker that
takes it completes it. Every write of a holding worker is fenced by its token.
"""

from __future__ import annotations

import secrets
from typing import Final

from tai42_skeleton.sessions.settings import sessions_settings

#: The one predicate of a lapsed hold, on a row of either table.
LAPSED: Final = "(holder IS NULL OR lease_until < now())"

#: The ``lease_until`` one lease ahead of now; its one parameter is the lease's length in seconds.
LEASE_AHEAD: Final = "now() + make_interval(secs => %(lease)s)"


def new_holder_token() -> str:
    """A fresh worker's token for the hold it takes."""
    return secrets.token_hex(16)


def lease_seconds() -> int:
    """The length of one hold's lease, a session holder's."""
    return sessions_settings().lease_seconds


__all__ = ["LAPSED", "LEASE_AHEAD", "lease_seconds", "new_holder_token"]
