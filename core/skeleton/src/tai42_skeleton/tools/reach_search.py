"""A tool reach's listing line and its search: the one ranking every reach of a model's tools answers by."""

from __future__ import annotations

import re
from collections.abc import Sequence

from tai42_contract.agent_kinds import BridgeTool

from tai42_skeleton.settings.tool_search import tool_search_settings


def tool_line(description: str | None) -> str:
    """A tool's one line: the first line of its description, ``""`` where it has none."""
    text = (description or "").strip()
    return text.splitlines()[0] if text else ""


_NAME_SEPARATORS = re.compile("[_-]")


def _whole_word(word: str) -> re.Pattern[str]:
    """Matches ``word`` with no word character on either side.

    The literal comes first, so a search jumps to it instead of testing every position of the text.
    """
    literal = re.escape(word)
    return re.compile(rf"{literal}(?<!\w{literal})(?!\w)")


def rank_reach(entries: Sequence[BridgeTool], query: str, max_results: int | None) -> list[BridgeTool]:
    """``entries`` ranked by how well ``query``'s words match their names and lines, the best ``max_results``.

    A word matches where it is the entry's whole name, a whole word of it (split at ``_`` and ``-``) or a whole
    word of its line. Entries matching more of the query's different words come first, then those matched more
    often, then by name; an entry no word matches is left out. ``max_results`` absent is the search's setting; one
    below 1 raises :class:`ValueError`.
    """
    if max_results is not None and max_results < 1:
        raise ValueError(f"max_results must be at least 1, got {max_results}")
    limit = max_results if max_results is not None else tool_search_settings().search_max_results
    words = {word: _whole_word(word) for word in query.lower().split()}
    scored: list[tuple[int, int, BridgeTool]] = []
    for entry in entries:
        name, line = entry.name.lower(), entry.description.lower()
        name_words = _NAME_SEPARATORS.split(name)
        counts = [
            (name_words.count(word) or int(word == name)) + len(whole_word.findall(line))
            for word, whole_word in words.items()
        ]
        if any(counts):
            scored.append((sum(map(bool, counts)), sum(counts), entry))
    scored.sort(key=lambda match: (-match[0], -match[1], match[2].name))
    return [entry for _, _, entry in scored[:limit]]


__all__ = ["rank_reach", "tool_line"]
