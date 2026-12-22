"""The checks of what a kind hands the platform, before any of it is stored or published."""

from __future__ import annotations

from typing import Any

from tai42_contract.agent_kinds import KindEvent, kind_event_refusal

from tai42_skeleton.runs.recorded_values import row_value
from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.log import LIVE_ONLY_EVENTS


def refuse_unrecordable(name: str, value: Any) -> None:
    """Refuse the act that hands ``value``, called ``name`` in the refusal, where Postgres refuses it."""
    try:
        row_value(value)
    except ValueError as exc:
        raise ActRefusedError(f"{name} cannot be recorded: {exc}") from exc


def event_refusal(kind: str, event: KindEvent) -> str | None:
    """The refusal of what ``kind`` emitted; ``None`` for an event of the vocabulary the log can hold.

    A live-only event is never logged, so only its vocabulary is checked.
    """
    refusal = kind_event_refusal(kind, event)
    if refusal is not None or event.event in LIVE_ONLY_EVENTS:
        return refusal
    try:
        row_value([event.frame_id, event.data.model_dump(mode="json")])
    except ValueError as exc:
        return f"kind {kind} emitted {event.event} the log cannot hold: {exc}"
    return None


__all__ = ["event_refusal", "refuse_unrecordable"]
