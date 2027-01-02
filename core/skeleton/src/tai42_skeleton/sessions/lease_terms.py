"""The SQL terms of a worker's hold on a row, whose ``holder`` names its token until its ``lease_until``."""

from __future__ import annotations

from typing import Final

from psycopg import sql

#: The one predicate of a lapsed hold.
LAPSED: Final = sql.SQL("(holder IS NULL OR lease_until < now())")

#: The ``lease_until`` one lease ahead of now; its one parameter is the lease's length in seconds.
LEASE_AHEAD: Final = sql.SQL("now() + make_interval(secs => %(lease)s)")

__all__ = ["LAPSED", "LEASE_AHEAD"]
