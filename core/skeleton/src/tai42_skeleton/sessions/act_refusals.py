"""The platform's refusal of a kind's act: the one root every refusal beneath the kind's runtime is raised as."""

from __future__ import annotations


class ActRefusedError(Exception):
    """The platform refuses a kind's act; its text is the refusal's, the text the kind reads."""


class LeftToNextHolderError(ActRefusedError):
    """The act came once its holder had ended, or was waiting when it ended: it is left to the next holder."""


def turn_ended_text(turn: int) -> str:
    """The refusal of an act of turn ``turn``, which has ended."""
    return f"turn {turn} ended"


def work_not_open_text(work_id: str) -> str:
    """The refusal of an act of the work ``work_id``, which is not open."""
    return f"work {work_id} is not open"


__all__ = ["ActRefusedError", "LeftToNextHolderError", "turn_ended_text", "work_not_open_text"]
