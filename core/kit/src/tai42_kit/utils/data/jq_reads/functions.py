"""How :mod:`.jq_reads` reads the functions a jq program defines and its calls of them.

A run of ``def``s binds each function over the defs after it and the rest of its pipe, keyed by name and arity
(:func:`define`); a def's body sees the defs before it and the def itself. A call of it evaluates its body on the
call's input in the scope the def was made in, with a frame that binds the parameters only: a filter argument is
evaluated where the body applies it, a ``$x`` argument on the call's input (:func:`call`). Which function a call names
is settled by the parser, by jq's scoping; a function's call of itself inside its own body is never an outer def of the
same name; it is read as :mod:`~tai42_kit.utils.data.jq_reads.recursion` says.

A variable is read through its :class:`Binding`, the frame that binds it and its name: two frames binding one name are
two bindings, so what a test learns of one tells nothing of the other.
"""

from bisect import bisect_left
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from operator import itemgetter
from typing import NamedTuple

from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.tokens import Token
from tai42_kit.utils.data.jq_reads.values import Value

__all__ = ["Apply", "Argument", "Binding", "Body", "Closure", "Scope", "call", "define", "readable"]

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

    def variable(self, name: str) -> "Binding | None":
        """The nearest binding of ``$name``, or ``None`` where nothing binds it."""
        scope: Scope | None = self
        while scope is not None:
            if name in scope.variables:
                return Binding(scope, name)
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


class Binding:
    """A variable's binding: the frame that binds it, and its name.

    Two are one binding only when they name the same frame object: two frames that bind equal values are still two
    bindings. A binding holds its frame, so no other frame takes its identity while it lives.
    """

    __slots__ = ("_hash", "frame", "name")

    def __init__(self, frame: Scope, name: str) -> None:
        """The binding of ``$name`` in ``frame``, which binds it."""
        self.frame = frame
        self.name = name
        self._hash = hash((id(frame), name))

    @property
    def value(self) -> Value:
        """The value the binding holds."""
        return self.frame.variables[self.name]

    def __eq__(self, other: object) -> bool:
        """Whether ``other`` binds the same name in the same frame."""
        return isinstance(other, Binding) and other.frame is self.frame and other.name == self.name

    def __hash__(self) -> int:
        """The hash of the frame's identity and the name."""
        return self._hash

    def __repr__(self) -> str:
        """``Binding($name)``."""
        return f"Binding(${self.name})"


def readable(bindings: Collection[Binding], scopes: Iterable[Scope]) -> frozenset[Binding]:
    """The bindings among ``bindings`` that code read in one of ``scopes`` may read.

    Code reads a variable through the frames of its scope, nearest first, and the functions it calls through the same
    frames; a function's body reads through the frames of the scope it was made in, a filter argument's through the
    caller's. So a binding is readable when its frame is on the chain of one of ``scopes``, or on the chain of the
    scope of a function bound on such a chain, and so on. A frame made later binds no binding given here.

    A frame binds either the defs of one run (:func:`define`), each made over the frame's own functions and parent, so
    they lead to no frame its chain does not, or the parameters of one call (:func:`call`), each made over the
    caller's scope.
    """
    wanted = {id(binding.frame) for binding in bindings}
    found: set[int] = set()
    seen: set[int] = set()
    pending = list(scopes)
    while pending and found != wanted:
        scope: Scope | None = pending.pop()
        while scope is not None and id(scope) not in seen:
            seen.add(id(scope))
            if id(scope) in wanted:
                found.add(id(scope))
            pending.extend(_made_elsewhere(scope))
            scope = scope.parent
    return frozenset(binding for binding in bindings if id(binding.frame) in found)


def _made_elsewhere(frame: Scope) -> list[Scope]:
    """The scopes of the functions ``frame`` binds when they were made over another scope: a call's parameters."""
    first = next(iter(frame.functions.values()), None)
    if first is None or first[0][1].scope.functions is frame.functions:
        return []
    return [closure.scope for bound in frame.functions.values() for _, closure in bound]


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


Body = Callable[[Value, tuple[Argument, ...]], Value]
"""The evaluation of a call's body on an input, its parameters bound to the arguments."""

Apply = Callable[[Closure, Value, tuple[Argument, ...], Body], Value]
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
    is the argument as a closure over the caller's scope, applied where the body applies it. ``apply`` is handed the
    arguments and the evaluation of the body, whose scope's cost is told to ``charge``.
    """
    closure = env.bound_function(f"{node.name}/{len(node.children)}")
    arguments = tuple(
        Argument(arg, env, evaluate(arg, v, env) if param.kind == "var" else None)
        for param, arg in zip(closure.params, node.children, strict=True)
    )

    def body(v: Value, arguments: tuple[Argument, ...]) -> Value:
        variables: dict[str, Value] = {}
        functions: dict[str, Closure] = {}
        for param, argument in zip(closure.params, arguments, strict=True):
            if argument.value is not None:
                variables[param.text] = argument.value
            functions[f"{param.text}/0"] = Closure((), argument.node, argument.env)
        return evaluate(closure.body, v, closure.scope.binding(charge, variables, functions))

    return apply(closure, v, arguments, body)
