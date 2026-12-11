"""How :mod:`.jq_reads` reads the functions a jq program defines and its calls of them.

A ``def`` binds a function over the rest of its pipe, keyed by name and arity (:func:`define`). A call of it
evaluates its body on the call's input in the scope the def was made in, the function itself bound there: a filter
argument is evaluated where the body applies it, a ``$x`` argument on the call's input (:func:`call`). Which function a
call names is settled by the parser, by jq's scoping; a function's call of itself inside its own body is never an outer
def of the same name. Its result may be anything the body returns on another input: the input and arguments of that
call, or a value the body takes from the scope its def was made in (:func:`captured`).
"""

from collections.abc import Callable, Iterator, Mapping
from typing import NamedTuple

from tai42_kit.utils.data.jq_reads.syntax import SyntaxNode
from tai42_kit.utils.data.jq_reads.tokens import Token
from tai42_kit.utils.data.jq_reads.values import Value

__all__ = ["Closure", "Scope", "call", "captured", "define"]


class Closure(NamedTuple):
    """A function the program defines: its parameter tokens, its body and the scope it was defined in."""

    params: tuple[Token, ...]
    body: SyntaxNode
    scope: "Scope"


class Scope(NamedTuple):
    """What a point of the program binds: ``$x`` variables and ``name/arity`` functions (jq's own function key)."""

    variables: Mapping[str, Value]
    functions: Mapping[str, Closure]

    def binding(
        self,
        charge: Callable[[int], None],
        variables: Mapping[str, Value] | None = None,
        functions: Mapping[str, Closure] | None = None,
    ) -> "Scope":
        """This scope with ``variables`` and ``functions`` bound over its own, a later binding of a name winning.

        Each map that changes is built once, and its size is told to ``charge``: building a scope costs every binding
        it holds.
        """
        bound_variables, bound_functions = self.variables, self.functions
        if variables:
            bound_variables = {**self.variables, **variables}
            charge(len(bound_variables))
        if functions:
            bound_functions = {**self.functions, **functions}
            charge(len(bound_functions))
        return Scope(bound_variables, bound_functions)


def define(node: SyntaxNode, env: Scope, charge: Callable[[int], None]) -> Scope:
    """The scope the rest of the def ``node`` is read in: ``env`` with the def bound, its cost told to ``charge``."""
    body, _rest = node.children
    return env.binding(charge, functions={f"{node.name}/{len(node.toks)}": Closure(node.toks, body, env)})


def call(
    evaluate: Callable[[SyntaxNode, Value, Scope], Value],
    charge: Callable[[int], None],
    node: SyntaxNode,
    v: Value,
    env: Scope,
) -> Value:
    """The ``local_call`` ``node`` on ``v``, its function's body read with ``evaluate`` (the evaluator's ``eval``).

    A ``$x`` parameter is the argument's value on ``v`` (bound as ``$x`` and as the filter ``x``); a filter parameter
    is the argument as a closure over the caller's scope, applied where the body applies it. The body's scope is built
    once, its cost told to ``charge``.
    """
    key = f"{node.name}/{len(node.children)}"
    closure = env.functions[key]
    variables: dict[str, Value] = {}
    functions = {key: closure}
    for param, arg in zip(closure.params, node.children, strict=True):
        if param.kind == "var":
            variables[param.text] = evaluate(arg, v, env)
        functions[f"{param.text}/0"] = Closure((), arg, env)
    return evaluate(closure.body, v, closure.scope.binding(charge, variables, functions))


def captured(closure: Closure) -> Iterator[tuple[SyntaxNode, Scope]]:
    """Each node of ``closure``'s body, and of every function it calls from its def's scope, with that scope.

    A variable among them may be resolved in its scope; a name the body binds itself resolves there to an outer
    binding of that name or to nothing, which reads more, never less.
    """
    seen = {id(closure)}
    pending = [(closure.body, closure.scope)]
    while pending:
        node, scope = pending.pop()
        yield node, scope
        pending.extend((child, scope) for child in (*node.children, *(n for group in node.extra for n in group)))
        called = scope.functions.get(f"{node.name}/{len(node.children)}") if node.kind == "local_call" else None
        if called is not None and id(called) not in seen:
            seen.add(id(called))
            pending.append((called.body, called.scope))
