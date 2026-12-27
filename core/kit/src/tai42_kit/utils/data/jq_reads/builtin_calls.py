"""The builtin calls of the jq read analysis: what a call consumes, the value it yields, and what it decides as a test.

No builtin is modelled beyond the output category of ``type`` (a string), ``not`` (a boolean) and ``length`` (a
number) (:data:`~tai42_kit.utils.data.jq_reads.values.BUILTIN_OUTPUTS`): a builtin call consumes its input and the
outputs of its arguments, so ``length``, ``keys``, ``to_entries``, ``getpath``, ``paths``, ``del`` or ``map`` over
the ``.`` or a whole source read it whole. ``select(f)`` is no call here: it is parsed as jq defines it
(:class:`~tai42_kit.utils.data.jq_reads.syntax.JqParser`). ``empty``, ``now`` and ``error(msg)`` consume no input:
``empty`` yields nothing, ``now`` yields the time and ``error(msg)`` raises its message, the output of its argument,
which it consumes; a bare ``error`` raises its input, so it consumes it. The message of ``error(msg)`` runs on the
``.`` itself, as jq runs it. Every other call's arguments see the ``.`` as a value of unknown category (its reads
are still recorded) and every other input as unknown: what a builtin passes its filter argument is not followed, so
nothing is asserted inside it from the input's type. A dynamic index (``.a[$k]``) asserts nothing.

As a condition, ``IN(s)`` and ``IN(source; s)`` test whether an output of the input (of
``source``) equals an output of ``s``, consumed as any other call is: the values they compare decide it
(:meth:`~tai42_kit.utils.data.jq_reads.narrowing.Narrowing.membership`), and they refine no value.
"""

from collections.abc import Callable
from typing import Final

from tai42_kit.utils.data.jq_reads.functions import Scope
from tai42_kit.utils.data.jq_reads.narrowing import Condition, Narrowing
from tai42_kit.utils.data.jq_reads.outputs import yields
from tai42_kit.utils.data.jq_reads.recorder import ReadRecorder
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.values import BUILTIN_OUTPUTS, Alt, Value, computed

__all__ = ["BuiltinCalls", "argument_input"]

Evaluate = Callable[[SyntaxNode, Value, Scope], Value]

# The builtins whose argument is a path expression into their input.
_PATH_BUILTINS: Final = frozenset({"path", "del", "pick"})
_INPUT_FREE_BUILTINS: Final = frozenset({"empty/0", "error/1", "now/0"})
"""The builtins, by ``name/arity``, whose input reaches neither their output nor their error."""
_MEMBERSHIP: Final = "IN"


class BuiltinCalls:
    """The builtin calls of one analysis."""

    def __init__(self, evaluate: Evaluate, reads: ReadRecorder, charge: Callable[[int], None]) -> None:
        """Calls evaluated by ``evaluate``, read through ``reads``, their steps ``charge``-d."""
        self._eval = evaluate
        self._reads = reads
        self._charge = charge

    def value(self, node: SyntaxNode, v: Value, env: Scope) -> Value:
        """The value of the builtin call ``node`` on the input ``v``."""
        if f"{node.name}/{len(node.children)}" in _INPUT_FREE_BUILTINS:
            self._consume_arguments(node, v, env)  # the message reads the call's input as any program does
        else:
            self.consume(node, v, env)
        if node.children:
            return computed("any")
        return computed(BUILTIN_OUTPUTS.get(node.name, "any"))

    def membership(self, node: SyntaxNode, v: Value, env: Scope) -> Condition | None:
        """The call ``node`` as a condition when it is a membership test, else ``None``."""
        arity = len(node.children)
        if node.name != _MEMBERSHIP or arity not in (1, 2):
            return None
        self._reads.consume(v)
        given = argument_input(v)
        compared = [self._eval(argument, given, env) for argument in node.children]
        for value in compared:
            self._reads.consume(value)
        if arity == 1:
            source, source_yields = v, True
        else:
            source, source_yields = compared[0], yields(node.children[0])
        members = node.children[-1]
        holds, fails = Narrowing.membership(source, compared[-1], both_yield=source_yields and yields(members))
        return Condition(computed("boolean"), holds, fails)

    def consume(self, node: SyntaxNode, v: Value, env: Scope) -> None:
        """Consume a builtin call's input and the outputs of its arguments (see the module docstring)."""
        self._reads.consume(v)
        self._consume_arguments(node, argument_input(v), env)

    def _consume_arguments(self, node: SyntaxNode, given: Value, env: Scope) -> None:
        """Consume the outputs of a call's arguments, each evaluated on ``given``."""
        for argument in node.children:
            value = self._eval(argument, given, env)
            if node.name in _PATH_BUILTINS:
                self._charge(len(value) * len(given))
                self._reads.record_path_target(value, given)
            self._reads.consume(value)


def argument_input(v: Value) -> Value:
    """What a call's argument is applied to where the body that applies it is not followed: a value of unknown category.

    The program's own input stays a read of it.
    """
    return frozenset(Alt("any", (), alt.copy) if alt.origin == () else Alt("any", None) for alt in v)
