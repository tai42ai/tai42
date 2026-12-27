"""The tree a parsed jq program is: its nodes, and the pipe stages that bind."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final

from tai42_kit.utils.data.jq_reads.tokens import Token

__all__ = ["BINDING_STAGES", "SyntaxNode", "path_ends", "walk"]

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


def path_ends(node: SyntaxNode) -> Iterator[SyntaxNode]:
    """The key steps that end the paths of the path expression ``node``.

    A path ends at the last stage of a pipe, at each operand of a comma, at each branch of an ``if``, at the body of a
    ``try`` and at the last operand of ``//`` (the operands before it are tested); one that ends inside any other
    expression (a call, an element step, a dynamic index, ``..``) is not followed.
    """
    if node.kind == "key":
        yield node
    elif node.kind in ("pipe", "alt"):
        yield from path_ends(node.children[-1])
    elif node.kind == "comma":
        for operand in node.children:
            yield from path_ends(operand)
    elif node.kind == "if":
        for branch in (*node.children[1::2], *(group[0] for group in node.extra)):
            yield from path_ends(branch)
    elif node.kind == "try":
        yield from path_ends(node.children[0])


def walk(node: SyntaxNode) -> Iterator[SyntaxNode]:
    """``node`` and every node under it."""
    pending = [node]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(node.children)
        pending.extend(child for group in node.extra for child in group)
