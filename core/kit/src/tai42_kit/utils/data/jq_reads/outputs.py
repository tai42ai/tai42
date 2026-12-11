r"""Which jq programs always yield an output, and which always yield one jq takes as true, read off their syntax.

Both are claims about every run that does not raise. A program :func:`yields` when it gives at least one output: a
path step, a literal, a variable, an array construction, a builtin of :data:`BUILTIN_OUTPUTS`, and a string, object,
pipe, comparison or operator whose parts all yield; a comma yields when either side does, an ``if`` when its
conditions and branches do (a missing ``else`` gives its input), ``a // b`` when ``b`` does or ``a`` always yields a
true output. An iteration, ``empty``, ``try``, a fold and any other call may give none.

A program :func:`yields_truthy` when one of its outputs is neither ``null`` nor ``false``: a number, a literal other
than ``false`` and ``null``, an array construction, a string or an object construction that yields, a builtin whose
output category is always true, a comma either side of which does, ``a // b`` when either side does, a pipe or an
``as`` whose source yields and whose body does, and an ``if`` whose conditions yield and whose every branch, its
``else`` included, does. ``a // b`` runs ``b`` only where ``a`` gives no such output.
"""

from tai42_kit.utils.data.jq_reads.syntax import SyntaxNode
from tai42_kit.utils.data.jq_reads.values import BUILTIN_OUTPUTS, TRUTHY_CATEGORIES

__all__ = ["yields", "yields_truthy"]

_ALWAYS = frozenset({"identity", "recurse", "number", "literal", "var", "collect"})
_WHEN_ALL_PARTS = frozenset(
    {"key", "number_index", "number_indexes", "slice", "dynamic_index", "pipe", "as", "compare", "consume_op", "entry"}
)


def yields(node: SyntaxNode) -> bool:
    """Whether every run of ``node`` that does not raise gives at least one output."""
    kind = node.kind
    if kind in _ALWAYS:
        return True
    if kind in _WHEN_ALL_PARTS or kind in ("object", "string"):
        return all(yields(child) for child in node.children)
    if kind == "comma":
        return any(yields(child) for child in node.children)
    if kind == "alt":
        return yields_truthy(node.children[0]) or yields(node.children[1])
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
    if kind in ("pipe", "as"):
        source, body = node.children
        return yields(source) and yields_truthy(body)
    if kind == "if":
        children = node.children
        conditions, branches = children[0::2], children[1::2]
        return (
            bool(node.extra)
            and all(yields(condition) for condition in conditions)
            and all(yields_truthy(branch) for branch in (*branches, node.extra[0][0]))
        )
    return kind == "call" and not node.children and BUILTIN_OUTPUTS.get(node.name) in TRUTHY_CATEGORIES
