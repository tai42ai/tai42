"""The split of a text too long for one message into ordered pieces."""

from __future__ import annotations


def split_message(text: str, max_chars: int) -> list[str]:
    """Split ``text`` into ordered pieces of at most ``max_chars`` characters.

    Breaks at the last newline or space in the window when there is one. The
    concatenation of the pieces is exactly ``text`` — nothing is dropped or reordered.
    """
    if max_chars <= 0:
        raise ValueError(f"max_chars must be positive, got {max_chars}")
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    remaining = text
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        cut = max(window.rfind("\n"), window.rfind(" "))
        # Hard-cut when a whitespace break would leave an empty head, so a run of
        # non-breakable characters still makes progress.
        if cut <= 0:
            cut = max_chars
        pieces.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        pieces.append(remaining)
    return pieces


__all__ = ["split_message"]
