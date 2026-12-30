"""Render a RAISED ``RunTerminalFailed``'s opaque outcome as a bounded RECORDED detail string.

A failed terminal RAISES :class:`~tai42_contract.interactions.RunTerminalFailed` carrying the
driver's outcome as an OPAQUE payload. :func:`failed_outcome_detail` is for what a door RECORDS or
LOGS about that failure: it reproduces the payload as-is, never reading a key inside it, CAPPED so a
large payload cannot bloat the recorded detail. A door that delivers the outcome as data delivers it
WHOLE, beside the plain :data:`FAILED_TERMINAL_MESSAGE`, never through this capped render.
"""

from __future__ import annotations

#: The one plain message a door delivers or records for a failed terminal, beside the outcome itself.
FAILED_TERMINAL_MESSAGE = "tool run failed"

#: A rendered outcome is capped, so a large payload cannot bloat the recorded detail.
FAILED_OUTCOME_DETAIL_LIMIT = 200

#: Appended to a value the cap clipped, so a truncated detail never reads as a complete one.
FAILED_OUTCOME_DETAIL_ELLIPSIS = "…(truncated)"


def capped_repr(value: object) -> str:
    """``value``'s repr, clipped to :data:`FAILED_OUTCOME_DETAIL_LIMIT` with an explicit truncation marker.

    Never silently: a clipped value that read as a whole one would make a recorded detail lie about
    the payload it came from. A value whose repr raises is named by its type and the error's.
    """
    try:
        text = repr(value)
    except Exception as exc:
        # The detail of a failure must never replace the failure it records.
        return f"<{type(value).__name__} whose repr raised {type(exc).__name__}>"
    if len(text) <= FAILED_OUTCOME_DETAIL_LIMIT:
        return text
    return text[:FAILED_OUTCOME_DETAIL_LIMIT] + FAILED_OUTCOME_DETAIL_ELLIPSIS


def failed_outcome_detail(outcome: object) -> str:
    """The internal recorded/logged detail for a RAISED :class:`RunTerminalFailed`, capped.

    The outcome is an OPAQUE payload the driver that failed wrote; the owning door records it as-is
    (capped), never pulling ``error_kind`` / ``missing_results`` / ``session_id`` out by name. This
    is the RECORDED detail only — a live caller the sync run-tool door serves is delivered the
    outcome whole as data, never this capped render.
    """
    return f"{FAILED_TERMINAL_MESSAGE}: {capped_repr(outcome)}"
