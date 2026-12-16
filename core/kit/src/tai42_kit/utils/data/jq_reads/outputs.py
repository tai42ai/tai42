r"""Which jq programs always yield an output, and which always yield one jq takes as true, read off their syntax.

Both are claims about every run that does not raise. A program :func:`yields` when it gives at least one output: a
path step, a literal, a variable, an array construction, a builtin of :data:`BUILTIN_OUTPUTS`, and a string, object,
pipe, comparison or operator whose parts all yield (an ``as`` stage yields when its source does); a comma yields when
one of its operands does, an ``if`` when its conditions and branches do (a missing ``else`` gives its input),
``a // b`` when ``b`` does or ``a`` always yields a true output. An iteration, ``empty``, ``try``, a fold, a run of
defs and any other call may give none.

A program :func:`yields_truthy` when one of its outputs is neither ``null`` nor ``false``: a number, a literal other
than ``false`` and ``null``, an array construction, a string or an object construction that yields, a builtin whose
output category is always true, a comma or a ``//`` one of whose operands does, a pipe whose stages before the last
yield and whose last stage does, and an ``if`` whose conditions yield and whose every branch, its ``else`` included,
does. ``a // b`` runs ``b`` only where ``a`` gives no such output.

A program :func:`never_yields` when no run gives an output: ``empty``, ``error`` and ``error(msg)``, a pipe one of whose
stages (an ``as`` stage's source) never yields, a comma none of whose operands yields, and an ``if`` none of whose
branches, its ``else`` included, yields.

A chain of path steps is walked along its targets in a loop, and every other chain is one node of its parts
(:class:`~tai42_kit.utils.data.jq_reads.syntax.JqParser`), so only real nesting costs recursion.
"""

from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.values import BUILTIN_OUTPUTS, TRUTHY_CATEGORIES

__all__ = ["never_yields", "yields", "yields_truthy"]

_ALWAYS = frozenset({"identity", "recurse", "number", "literal", "var", "collect"})
_WHEN_ALL_PARTS = frozenset({"pipe", "as", "compare", "consume_op", "arithmetic", "entry"})
# The path steps that yield where their target and their operands (a dynamic index, a slice's bounds) do.
_STEPS_WHEN_ALL_PARTS = frozenset({"key", "number_index", "number_indexes", "slice", "dynamic_index"})
# The builtins, by ``name/arity``, that give no output.
_NO_OUTPUT_BUILTINS = frozenset({"empty/0", "error/0", "error/1"})


def yields(node: SyntaxNode) -> bool:
    """Whether every run of ``node`` that does not raise gives at least one output."""
    while node.kind in _STEPS_WHEN_ALL_PARTS:
        target, *operands = node.children
        if not all(yields(operand) for operand in operands):
            return False
        node = target
    kind = node.kind
    if kind in _ALWAYS:
        return True
    if kind in _WHEN_ALL_PARTS or kind in ("object", "string"):
        return all(yields(child) for child in node.children)
    if kind == "comma":
        return any(yields(child) for child in node.children)
    if kind == "alt":
        *firsts, last = node.children
        return any(yields_truthy(first) for first in firsts) or yields(last)
    if kind == "if":
        return all(yields(child) for child in node.children) and all(yields(branch[0]) for branch in node.extra)
    return kind == "call" and not node.children and node.name in BUILTIN_OUTPUTS


def yields_truthy(node: SyntaxNode) -> bool:
    """Whether every run of ``node`` that does not raise gives an output that is neither ``null`` nor ``false``."""
    kind = node.kind
    if kind in ("number", "collect"):
        return True
    if kind == "literal":
        return node.name not in ("false", "null")
    if kind in ("string", "object"):
        return yields(node)
    if kind in ("comma", "alt"):
        return any(yields_truthy(child) for child in node.children)
    if kind == "pipe":
        *heads, last = node.children
        return all(yields(head) for head in heads) and yields_truthy(last)
    if kind == "if":
        children = node.children
        conditions, branches = children[0::2], children[1::2]
        return (
            bool(node.extra)
            and all(yields(condition) for condition in conditions)
            and all(yields_truthy(branch) for branch in (*branches, node.extra[0][0]))
        )
    return kind == "call" and not node.children and BUILTIN_OUTPUTS.get(node.name) in TRUTHY_CATEGORIES


def never_yields(node: SyntaxNode) -> bool:
    """Whether no run of ``node`` gives an output: every run raises or gives none."""
    kind = node.kind
    if kind == "call":
        return f"{node.name}/{len(node.children)}" in _NO_OUTPUT_BUILTINS
    if kind == "pipe":
        return any(
            never_yields(stage.children[0] if stage.kind == "as" else stage)
            for stage in node.children
            if stage.kind != "defs"
        )
    if kind == "comma":
        return all(never_yields(child) for child in node.children)
    if kind == "if":
        return bool(node.extra) and all(never_yields(branch) for branch in (*node.children[1::2], node.extra[0][0]))
    return False
