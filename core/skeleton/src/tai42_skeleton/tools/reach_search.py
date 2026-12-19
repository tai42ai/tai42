"""A tool reach's listing line and its search: the one ranking every reach of a model's tools answers by."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.agent_kinds import BridgeTool

from tai42_skeleton.settings.tool_search import tool_search_settings


def tool_line(description: str | None) -> str:
    """A tool's one line: the first line of its description, ``""`` where it has none."""
    text = (description or "").strip()
    return text.splitlines()[0] if text else ""


def rank_reach(entries: Sequence[BridgeTool], query: str, max_results: int | None) -> list[BridgeTool]:
    """``entries`` ranked by how often ``query``'s words occur in their names and lines, the best ``max_results``.

    ``max_results`` absent is the search's setting; one below 1 raises :class:`ValueError`. An entry no word
    occurs in is left out; ties go by name.
    """
    if max_results is not None and max_results < 1:
        raise ValueError(f"max_results must be at least 1, got {max_results}")
    limit = max_results if max_results is not None else tool_search_settings().search_max_results
    words = [word for word in query.lower().split() if word]
    scored: list[tuple[int, BridgeTool]] = []
    for entry in entries:
        text = f"{entry.name} {entry.description}".lower()
        score = sum(text.count(word) for word in words)
        if score:
            scored.append((score, entry))
    scored.sort(key=lambda pair: (-pair[0], pair[1].name))
    return [entry for _, entry in scored[:limit]]


__all__ = ["rank_reach", "tool_line"]
