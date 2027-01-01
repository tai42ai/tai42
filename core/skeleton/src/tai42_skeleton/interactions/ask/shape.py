"""The shape of an ask: what it asks and how, as its raiser passed it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from tai42_contract.interactions import AnswerMismatchPolicy, MediaItem


@dataclass(frozen=True)
class AskShape:
    """What an ask asks and how: the question, its format's arguments and its display, as its raiser passed them.

    ``interaction_id`` is the id a raiser names for its ask where its link carries it; else the draft mints one.
    """

    question: str
    options: list[str] | None = None
    data: Any = None
    pages: Any = None
    reaction_tool: str | None = None
    reactions: Any = None
    wording: Any = None
    link: str | Callable[[str], Awaitable[str]] | None = None
    group_id: str | None = None
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY
    sensitive: bool = False
    media: list[MediaItem | dict[str, Any]] | None = None
    payload: dict[str, Any] | None = None
    interaction_id: str | None = None
    time_zone: str | None = None


__all__ = ["AskShape"]
