r"""Renaming the calls of named jq defs inside a jq program, token by token.

The program is tokenized and spelled again from its tokens, so only a real call is renamed: an identifier followed by
``(``. A name spelled in a string literal's text is left alone; one called inside a
string's ``\(...)`` interpolation is renamed. Comments are dropped, and every other token keeps the line it was
typed on, and its column where no renamed call stands before it on that line: jq reads the same program.
"""

from __future__ import annotations

from collections.abc import Mapping

from tai42_kit.utils.data.jq_reads.tokens import spell, tokenize

__all__ = ["rename_calls"]


def rename_calls(program: str, renames: Mapping[str, str]) -> str:
    """``program`` with every call of a def named by a key of ``renames`` spelled with that key's value.

    Raises :class:`~tai42_kit.utils.data.jq_reads.errors.UnboundedProgramError` when ``program`` cannot be
    tokenized.
    """
    tokens = tokenize(program)
    return tokens[0].gap + spell(tokens, renames)
