"""The session's open work as the acts it holds back name it: the one refusal text, at the route and at the holder."""

from __future__ import annotations

from tai42_contract.sessions import SessionRecord

CLOSE_REFUSED = "close_refused"
"""The code a close refused for a running turn or open work carries, ``force`` its way past."""


def open_work_refusal(record: SessionRecord, *, closing: bool = False) -> str | None:
    """The refusal of an act the session's open work holds back, a close's with its way past; ``None`` for no work."""
    if not record.open_work:
        return None
    text = f"the session has {len(record.open_work)} open work items"
    return f"{text}; close with force to end them" if closing else text


__all__ = ["CLOSE_REFUSED", "open_work_refusal"]
