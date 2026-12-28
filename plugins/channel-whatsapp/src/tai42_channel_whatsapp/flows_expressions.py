"""The fixed text of a Flow expression, and the joining of such a text with a reference."""

from __future__ import annotations


def quoted(text: str) -> str:
    """``text`` as a string of a Flow expression."""
    escaped = text.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def joined(text: str, reference: str) -> str:
    """A component's text that reads ``text`` and then the value of ``reference``.

    A reference is filled only where it is the whole text or a member of an expression between
    backticks, whose members a blank joins (Flow JSON ≥ 6.0). A backtick of ``text`` is escaped, and
    a ``${`` of it is parted over two strings, so it opens no reference.
    """
    return f"`{_expression_text(text)} {reference}`"


def fixed(text: str) -> str:
    """A component's text that reads ``text`` as written, whatever characters it holds."""
    return f"`{_expression_text(text)}`"


def _expression_text(text: str) -> str:
    return quoted(text).replace("`", "\\`").replace("${", "$' '{")
