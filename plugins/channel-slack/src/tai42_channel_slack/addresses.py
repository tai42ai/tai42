"""The web addresses standing in a text, wrapped as Slack's own ``<address>`` links."""

from __future__ import annotations

import unicodedata
from collections.abc import Callable

import regex

__all__ = ["wrap_addresses"]

# What decides how a stretch of text is read, whichever comes first: a code span, an address its
# author already wrapped (with a label or without), or the start of a bare address.
_TOKEN = regex.compile(
    r"(?P<code>```.+?```|`[^`\n]+`)"
    r"|<(?P<link>https?://[^\p{White_Space}<>|]+(?:\|[^<>\n]+)?)>"
    r"|(?P<scheme>https?://)",
    regex.DOTALL,
)
# RFC 3986's reserved and unreserved characters and ``%``, and every character beyond ASCII but
# whitespace and a terminal mark.
_ADDRESS_CHARACTER = regex.compile(
    r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]|[^\x00-\x7F\p{White_Space}\p{Terminal_Punctuation}]"
)
_TRAILING_MARKS = frozenset("?!.,:;*_~'")


def _bracket_kind(character: str) -> str:
    # The two sides of one bracket differ in their Unicode names by the side alone.
    return unicodedata.name(character).replace("LEFT", "").replace("RIGHT", "")


def _body_end(text: str, start: int) -> int:
    """Where the address whose scheme ends at ``start`` stops, its trailing marks not yet trimmed."""
    opened: list[str] = []
    position = start
    while _ADDRESS_CHARACTER.match(text, position):
        character = text[position]
        category = unicodedata.category(character)
        if category == "Ps":
            opened.append(_bracket_kind(character))
        elif category == "Pe":
            kind = _bracket_kind(character)
            if kind not in opened:
                break
            opened.remove(kind)
        position += 1
    return position


def _entity_start(text: str, start: int, end: int) -> int | None:
    """Where a ``&name;`` closing ``text[start:end]`` begins, or ``None`` when none closes it."""
    position = end - 1
    while position > start and text[position - 1].isascii() and text[position - 1].isalnum():
        position -= 1
    return position - 1 if start < position < end - 1 and text[position - 1] == "&" else None


def _is_trimmed(character: str) -> bool:
    if character.isascii():
        return character in _TRAILING_MARKS
    category = unicodedata.category(character)
    return category[0] not in "LMN" and category != "Pe"


def _trimmed_end(text: str, start: int, end: int) -> int:
    """``end`` moved back over what trails the address ``text[start:end]`` without being part of it."""
    while end > start:
        if text[end - 1] == ";" and (entity := _entity_start(text, start, end)) is not None:
            end = entity
            continue
        # A combining mark goes with the character it follows.
        base = end - 1
        while base > start and unicodedata.category(text[base])[0] == "M":
            base -= 1
        if not _is_trimmed(text[base]):
            break
        end = base
    return end


def wrap_addresses(text: str, escape: Callable[[str], str]) -> str:
    """``text`` escaped by ``escape``, each web address in it wrapped as ``<address>``.

    The addresses are found in the text before the escape. One already written ``<address>`` or
    ``<address|label>`` stays that link, and a code span is only escaped.
    """
    parts: list[str] = []
    written = 0
    position = 0
    while token := _TOKEN.search(text, position):
        position = token.end()
        if token["code"] is not None:
            continue
        if token["link"] is not None:
            start, end, address = token.start(), token.end(), token["link"]
        else:
            start = token.start()
            end = _trimmed_end(text, position, _body_end(text, position))
            if end == position:
                continue
            address = text[start:end]
        parts += [escape(text[written:start]), f"<{escape(address)}>"]
        written = position = end
    parts.append(escape(text[written:]))
    return "".join(parts)
