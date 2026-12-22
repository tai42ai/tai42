"""The stored shape of a fire-later record's ``runs_as`` key and its per-mint fingerprint."""

from __future__ import annotations


def require_runs_as_fingerprint_pair(runs_as: str | None, runs_as_fingerprint: str | None) -> None:
    """Refuse a stored record whose ``runs_as_fingerprint`` is not present exactly where ``runs_as`` is.

    Raises ``ValueError``, the refusal a pydantic validator reports.
    """
    if (runs_as is None) != (runs_as_fingerprint is None):
        raise ValueError("runs_as_fingerprint is present exactly where runs_as is")
