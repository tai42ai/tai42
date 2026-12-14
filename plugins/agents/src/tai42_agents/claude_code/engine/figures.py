"""The figures of each result, its cost being what it added to the conversation's running total."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from claude_agent_sdk import ResultMessage

_INPUT_MEMBERS: Final = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


@dataclass(frozen=True, kw_only=True, slots=True)
class Figures:
    """What one result reports, each member ``None`` where it reports none."""

    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None


class ConversationCost:
    """The running total Claude Code reports, as of the last result read."""

    def __init__(self) -> None:
        """Start at a conversation that has cost nothing."""
        self._total = 0.0

    def resume(self, transcript: Iterable[Mapping[str, Any]]) -> None:
        """Start at the total the resumed transcript saved last, ``0`` where it saved none."""
        self._total = saved_total(transcript)

    def reset(self) -> None:
        """Start at ``0``, as a cleared conversation does."""
        self._total = 0.0

    def figures_of(self, result: ResultMessage) -> Figures:
        """The result's figures; to be called once for each result, in the order they are read."""
        usage = result.usage
        return Figures(
            input_tokens=None if usage is None else sum(usage.get(member) or 0 for member in _INPUT_MEMBERS),
            output_tokens=None if usage is None else usage.get("output_tokens") or 0,
            cost_usd=self._added_by(result.total_cost_usd),
        )

    def _added_by(self, total: float | None) -> float | None:
        # A result of a crash or of a failed start may report a zeroed total, which is no total.
        if total is None or total < self._total:
            return None
        added = total - self._total
        self._total = float(total)
        return added


def saved_total(transcript: Iterable[Mapping[str, Any]]) -> float:
    """The total of the transcript's last well-formed ``cost-state`` entry, ``0`` where it holds none."""
    saved = 0.0
    for entry in transcript:
        total = entry.get("totalCostUSD")
        if entry.get("type") == "cost-state" and isinstance(total, int | float) and not isinstance(total, bool):
            saved = float(total)
    return saved
