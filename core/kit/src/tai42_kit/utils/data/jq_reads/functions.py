"""How :mod:`.jq_reads` reads the functions a jq program defines and its calls of them.

A run of ``def``s binds each function over the defs after it and the rest of its pipe, keyed by name and arity
(:func:`define`); a def's body sees the defs before it and the def itself. A call of it evaluates its body on the
call's input in the scope the def was made in, with a frame that binds the parameters only: a filter argument is
evaluated where the body applies it, a ``$x`` argument on the call's input (:func:`call`). Which function a call names
is settled by the parser, by jq's scoping; a function's call of itself inside its own body is never an outer def of the
same name. Its result may be anything the body returns on another input: the input and arguments of that call, or a
value the body takes from the scope its def was made in (:func:`captured`).
"""

from bisect import bisect_left
from collections.abc import Callable, Iterator, Mapping, Sequence
from operator import itemgetter
from typing import NamedTuple

from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.tokens import Token
from tai42_kit.utils.data.jq_reads.values import Value

__all__ = ["Argument", "Closure", "Scope", "call", "captured", "define"]

_POSITION = itemgetter(0)


class Closure(NamedTuple):
    """A function the program defines: its parameter tokens, its body and the scope it was defined in."""

    params: tuple[Token, ...]
    body: SyntaxNode
    scope: "Scope"


class Scope(NamedTuple):
    """What a point of the program binds: a frame of variables and functions over the scope it was made in.

    A frame binds ``$x`` variables and ``name/arity`` functions (jq's own function key) over ``parent``. It maps each
    function key to the functions it binds the key to, each at its position in the frame: a run of defs binds a key
    once per def of that name, a call one function at position ``0``. A point inside a run's def sees only the
    first ``visible`` defs of the frame, the def itself the last of them; ``None`` sees the whole frame. A name is
    looked up frame by frame, nearest first, so a frame costs only its own bindings to build.
    """

    variables: Mapping[str, Value]
    functions: Mapping[str, Sequence[tuple[int, Closure]]]
    parent: "Scope | None" = None
    visible: int | None = None

    def binding(
        self,
        charge: Callable[[int], None],
        variables: Mapping[str, Value] | None = None,
        functions: Mapping[str, Closure] | None = None,
    ) -> "Scope":
        """A frame of ``variables`` and ``functions`` over this scope; their count is told to ``charge``."""
        variables, functions = variables or {}, functions or {}
        if not variables and not functions:
            return self
        charge(len(variables) + len(functions))
        return Scope(variables, {key: ((0, closure),) for key, closure in functions.items()}, self)

    def variable(self, name: str) -> Value | None:
        """The value the nearest binding of ``$name`` holds, or ``None`` where nothing binds it."""
        scope: Scope | None = self
        while scope is not None:
            if name in scope.variables:
                return scope.variables[name]
            scope = scope.parent
        return None

    def function(self, key: str) -> Closure | None:
        """The function the nearest visible binding of ``key`` (``name/arity``) holds, or ``None`` where none does."""
        scope: Scope | None = self
        while scope is not None:
            bound = scope.functions.get(key)
            if bound:
                seen = len(bound) if scope.visible is None else bisect_left(bound, scope.visible, key=_POSITION)
                if seen:
                    return bound[seen - 1][1]
            scope = scope.parent
        return None

    def bound_function(self, key: str) -> Closure:
        """The function ``key`` names here; the parser binds every key a call names, so it is always bound."""
        closure = self.function(key)
        if closure is None:
            raise KeyError(key)
        return closure


def define(defs: Sequence[SyntaxNode], env: Scope, charge: Callable[[int], None]) -> Scope:
    """The scope the rest of the run of ``defs`` is read in: one frame over ``env`` binding every def in order.

    Each def's function is read in that frame as far as the defs before it and itself, so its body's call of itself
    finds it. The run's length is told to ``charge``.
    """
    functions: dict[str, list[tuple[int, Closure]]] = {}
    for position, node in enumerate(defs):
        (body,) = node.children
        closure = Closure(node.toks, body, Scope({}, functions, env, position + 1))
        functions.setdefault(f"{node.name}/{len(node.toks)}", []).append((position, closure))
    charge(len(defs))
    return Scope({}, functions, env)


class Argument(NamedTuple):
    """What a call binds one parameter of its function to.

    The argument, the caller's scope, and for a ``$x`` parameter the argument's value on the call's input (``None``
    for a filter parameter).
    """

    node: SyntaxNode
    env: Scope
    value: Value | None


Apply = Callable[[Closure, Value, tuple[Argument, ...], Callable[[], Value]], Value]
"""How a call's body is evaluated: given the function, the input, the arguments and the evaluation of the body."""


def call(
    evaluate: Callable[[SyntaxNode, Value, Scope], Value],
    charge: Callable[[int], None],
    apply: Apply,
    node: SyntaxNode,
    v: Value,
    env: Scope,
) -> Value:
    """The ``local_call`` ``node`` on ``v``, its function's body read with ``evaluate`` (the evaluator's ``eval``).

    A ``$x`` parameter is the argument's value on ``v`` (bound as ``$x`` and as the filter ``x``); a filter parameter
    is the argument as a closure over the caller's scope, applied where the body applies it. The arguments are bound
    here; ``apply`` is handed the evaluation of the body, whose scope is built once, its cost told to ``charge``.
    """
    closure = env.bound_function(f"{node.name}/{len(node.children)}")
    arguments = tuple(
        Argument(arg, env, evaluate(arg, v, env) if param.kind == "var" else None)
        for param, arg in zip(closure.params, node.children, strict=True)
    )

    def body() -> Value:
        variables: dict[str, Value] = {}
        functions: dict[str, Closure] = {}
        for param, argument in zip(closure.params, arguments, strict=True):
            if argument.value is not None:
                variables[param.text] = argument.value
            functions[f"{param.text}/0"] = Closure((), argument.node, argument.env)
        return evaluate(closure.body, v, closure.scope.binding(charge, variables, functions))

    return apply(closure, v, arguments, body)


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
        called = scope.function(f"{node.name}/{len(node.children)}") if node.kind == "local_call" else None
        if called is not None and id(called) not in seen:
            seen.add(id(called))
            pending.append((called.body, called.scope))
