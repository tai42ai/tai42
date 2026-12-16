"""The tree a parsed jq program is: its nodes, and the pipe stages that bind."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final

from tai42_kit.utils.data.jq_reads.tokens import Token

__all__ = ["BINDING_STAGES", "SyntaxNode", "walk"]

BINDING_STAGES: Final = frozenset({"as", "defs"})
"""The pipe stages that bind for the stages after them and pass their input on: ``E as $x`` and a run of defs."""


@dataclass(frozen=True)
class SyntaxNode:
    """One node of a parsed program."""

    kind: str
    children: tuple["SyntaxNode", ...] = ()
    # a field / key name, an object entry's key when it is a word, a literal string or a variable shorthand, a
    # variable or function name, an operator, a scalar literal's text, or the bound a one-bound slice gives ("lower"
    # for `[i:]`, "upper" for `[:j]`)
    name: str = ""
    # a string's token (its parsed interpolations are its children), a def's params, or the operators between the
    # operands of an arithmetic chain
    toks: tuple[Token, ...] = ()
    extra: tuple[tuple["SyntaxNode", ...], ...] = field(default=())


def walk(node: SyntaxNode) -> Iterator[SyntaxNode]:
    """``node`` and every node under it."""
    pending = [node]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(node.children)
        pending.extend(child for group in node.extra for child in group)
